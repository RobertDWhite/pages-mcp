"""pages-mcp — host static sites/artifacts in-cluster, with an MCP upload tool.

One FastMCP streamable-HTTP app on :8080, two planes dispatched by Host header:

  * Control plane (bearer-gated):  https://pages-mcp.internal.white.fm/mcp
      MCP tools: deploy_site, list_sites, get_site, delete_site.
  * Serving plane (open on tailnet): https://<site>.pages.internal.white.fm/...
      Each site gets its own subdomain under the SERVE_HOST zone; files come from
      SITES_DIR/<site>/. A <base href="/"> is injected into served HTML (when none
      is present) so relative-path multi-file sites resolve from the site root.
      The apex (https://pages.internal.white.fm/) serves a directory index.
  * Writable data files (opt-in per site): a site may list JSON files in
      pages-writable.json that browsers can PUT back, e.g. a page that saves
      user-curated state. Only on WRITE_HOSTS, only listed paths, JSON only,
      size-capped, If-Match for lost-update protection; each write is committed
      to the git mirror and survives redeploys of the site.
  * Git mirror (optional, GIT_REMOTE): every change is committed and pushed, and
      an empty volume is restored from it. Image files are never committed, so
      they are not restored either -- redeploy them from their source.

Auth (Claude -> control plane): static bearer MCP_TOKEN, plus any extra tokens
in MCP_TOKENS (comma-separated, one per client so each can be revoked on its
own). /healthz is open.
Sites persist on a volume at SITES_DIR (default /data/sites).
"""

import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import shutil
import shlex
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.background import BackgroundTask
from starlette.routing import Route

MCP_TOKEN = os.environ.get("MCP_TOKEN", "")
# Accepted bearer tokens: MCP_TOKEN plus any in MCP_TOKENS (comma-separated).
# None set = auth disabled (don't run that way).
MCP_TOKENS = [
    t
    for t in [MCP_TOKEN.strip()]
    + [x.strip() for x in os.environ.get("MCP_TOKENS", "").split(",")]
    if t
]


def _token_ok(header: str) -> bool:
    if not MCP_TOKENS:
        return True
    if not header.startswith("Bearer "):
        return False
    got = header[len("Bearer "):].encode()
    ok = False
    for t in MCP_TOKENS:  # check all, constant-time each
        ok |= hmac.compare_digest(got, t.encode())
    return ok
PORT = int(os.environ.get("PORT", "8080"))
SITES_DIR = Path(os.environ.get("SITES_DIR", "/data/sites"))
# Serve zone(s): each site is hosted at https://<name>.<serve-host>/. SERVE_HOST
# may be a comma-separated list (e.g. an internal host plus a public,
# Authentik-gated host that proxies straight to this service); a site is served
# for any of them. The first is canonical for display URLs and the apex index.
SERVE_HOSTS = [
    h.strip().lower()
    for h in os.environ.get("SERVE_HOST", "pages.internal.white.fm").split(",")
    if h.strip()
]
SERVE_HOST = SERVE_HOSTS[0]
MCP_HOST = os.environ.get("MCP_HOST", "pages-mcp.internal.white.fm").lower()
PUBLIC_SCHEME = os.environ.get("PUBLIC_SCHEME", "https")
# Per-site total upload cap (bytes); protects the backing volume.
MAX_TOTAL_BYTES = int(os.environ.get("MAX_TOTAL_BYTES", str(64 * 1024 * 1024)))
# Writable data files: browsers may PUT a site's opted-in JSON files, but only via
# these serve zones. Defaults to the canonical (internal) zone so that a site also
# published on a public zone stays read-only there.
WRITE_HOSTS = [
    h.strip().lower()
    for h in os.environ.get("WRITE_HOSTS", SERVE_HOST).split(",")
    if h.strip()
]
WRITABLE_CONFIG = "pages-writable.json"
MAX_WRITABLE_BYTES = int(os.environ.get("MAX_WRITABLE_BYTES", str(1024 * 1024)))
GIT_REMOTE = os.environ.get("GIT_REMOTE", "").strip()
GIT_SSH_KEY = os.environ.get("GIT_SSH_KEY", "").strip()
GIT_KNOWN_HOSTS = os.environ.get("GIT_KNOWN_HOSTS", "").strip()
GIT_AUTHOR_NAME = os.environ.get("GIT_AUTHOR_NAME", "pages-mcp")
GIT_AUTHOR_EMAIL = os.environ.get("GIT_AUTHOR_EMAIL", "pages-mcp@white.fm")
# Images are never committed to the git mirror: they are served from the volume
# and kept at their source (e.g. Synology), not in git history.
GIT_EXCLUDE_EXTS = (
    "jpg", "jpeg", "png", "gif", "webp", "heic", "heif", "avif",
    "bmp", "tif", "tiff", "svg", "ico",
)

# DNS-label-ish: 1-63 chars, lowercase alnum + '-', not leading/trailing '-'.
SITE_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
RESERVED_NAMES = {"mcp", "healthz", "favicon.ico", "robots.txt"}

for _ext, _type in (
    (".js", "text/javascript"),
    (".mjs", "text/javascript"),
    (".css", "text/css"),
    (".svg", "image/svg+xml"),
    (".json", "application/json"),
    (".wasm", "application/wasm"),
    (".woff2", "font/woff2"),
    (".webmanifest", "application/manifest+json"),
):
    mimetypes.add_type(_type, _ext)

mcp = FastMCP(
    "pages",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


# --- helpers --------------------------------------------------------------

def _site_url(name: str) -> str:
    return f"{PUBLIC_SCHEME}://{name}.{SERVE_HOST}/"


def _req_host(request: Request) -> str:
    return (request.headers.get("host") or "").split(":")[0].lower()


def _is_serve_host(host: str) -> bool:
    """True for the content plane: any serve-host apex or <label>.<serve-host>."""
    return any(host == h or host.endswith("." + h) for h in SERVE_HOSTS)


def _site_from_host(host: str) -> str | None:
    """Site name from a serve Host, or None for an apex / non-content host.

    <name>.<serve-host> -> "<name>" (single label, must pass SITE_NAME_RE and not
    be reserved). Any serve-host apex and anything else -> None.
    """
    for serve_host in SERVE_HOSTS:
        suffix = "." + serve_host
        if not host.endswith(suffix):
            continue
        label = host[: -len(suffix)]
        if "." in label or not SITE_NAME_RE.match(label) or label in RESERVED_NAMES:
            return None
        return label
    return None


def _site_dir(name: str) -> Path:
    if not isinstance(name, str) or not SITE_NAME_RE.match(name) or name in RESERVED_NAMES:
        raise ValueError(
            f"invalid site name {name!r}: use 1-63 lowercase letters/digits/'-' "
            "(not starting or ending with '-'), and not a reserved name"
        )
    return SITES_DIR / name


def _safe_member(root: Path, rel: str) -> Path:
    """Resolve rel within root, rejecting traversal/absolute/empty paths."""
    if not isinstance(rel, str) or not rel.strip("/") or "\x00" in rel:
        raise ValueError(f"invalid file path {rel!r}")
    rel = rel.lstrip("/")
    if rel.endswith("/"):
        raise ValueError(f"invalid file path {rel!r}")
    root_r = root.resolve()
    target = (root / rel).resolve()
    if target != root_r and root_r not in target.parents:
        raise ValueError(f"path escapes site root: {rel!r}")
    return target


def _site_stats(name: str) -> dict:
    d = _site_dir(name)
    files = total = 0
    latest = 0.0
    for p in d.rglob("*"):
        if p.is_file():
            st = p.stat()
            files += 1
            total += st.st_size
            latest = max(latest, st.st_mtime)
    return {
        "name": name,
        "url": _site_url(name),
        "files": files,
        "bytes": total,
        "modified": datetime.fromtimestamp(latest, tz=timezone.utc).isoformat() if latest else None,
    }


def _writable(site_root: Path) -> dict[str, int]:
    """A site's writable files, {relpath: max_bytes}, from its pages-writable.json.

    {"files": {"collages/saved.json": {"max_bytes": 262144}}}
    Only .json paths inside the site qualify, never the config itself; a missing
    or malformed config means nothing is writable.
    """
    try:
        cfg = json.loads((site_root / WRITABLE_CONFIG).read_text("utf-8"))
        files = cfg.get("files") if isinstance(cfg, dict) else None
    except (OSError, ValueError):
        return {}
    out: dict[str, int] = {}
    if not isinstance(files, dict):
        return out
    for rel, opts in files.items():
        if not isinstance(rel, str):
            continue
        rel = rel.strip("/")
        if not rel.endswith(".json") or rel == WRITABLE_CONFIG:
            continue
        try:
            _safe_member(site_root, rel)
        except ValueError:
            continue
        cap = opts.get("max_bytes") if isinstance(opts, dict) else None
        out[rel] = min(cap, MAX_WRITABLE_BYTES) if isinstance(cap, int) and cap > 0 else MAX_WRITABLE_BYTES
    return out


def _etag(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:32] + '"'


# --- git mirror (best-effort backup to GIT_REMOTE; never breaks the tools) ---

log = logging.getLogger("pages.git")
_git_lock = threading.Lock()
_git_ready = False
_git_ssh_command: "str | None" = None


def _git(*args, check=True):
    env = dict(os.environ)
    env["HOME"] = "/tmp"
    if _git_ssh_command:
        env["GIT_SSH_COMMAND"] = _git_ssh_command
    cmd = ["git", "-C", str(SITES_DIR), "-c", "safe.directory=*", *args]
    return subprocess.run(cmd, env=env, check=check, capture_output=True, text=True, timeout=120)


def _has_origin_main() -> bool:
    return _git("rev-parse", "--verify", "--quiet", "origin/main", check=False).returncode == 0


def _count_sites() -> int:
    if not SITES_DIR.exists():
        return 0
    return sum(1 for c in SITES_DIR.iterdir() if c.is_dir() and SITE_NAME_RE.match(c.name))


def _git_sync(message: str) -> None:
    """Commit the current SITES_DIR state and push to GIT_REMOTE. Never raises."""
    if not _git_ready:
        return
    with _git_lock:
        try:
            _git("add", "-A")
            if not _git("status", "--porcelain").stdout.strip():
                return
            _git("commit", "-q", "-m", message)
            _git("push", "-q", "origin", "HEAD:main")
            log.info("git: %s", message)
        except Exception as exc:
            log.warning("git sync failed (%s): %s", message, exc)


def _git_exclude_images() -> None:
    """Keep image files out of the mirror via the repo-local exclude file, which
    applies even if a site ships its own .gitignore."""
    info = SITES_DIR / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    rules = "".join(f"*.{e}\n*.{e.upper()}\n" for e in GIT_EXCLUDE_EXTS)
    (info / "exclude").write_text("# managed by pages-mcp: no images in git\n" + rules)


def git_setup() -> None:
    """Bind SITES_DIR to GIT_REMOTE: restore from git if the volume is empty,
    else adopt history (volume is authoritative). Best-effort; never raises."""
    global _git_ready, _git_ssh_command
    if not GIT_REMOTE:
        log.info("GIT_REMOTE unset; git mirror disabled")
        return
    try:
        SITES_DIR.mkdir(parents=True, exist_ok=True)
        if GIT_SSH_KEY and Path(GIT_SSH_KEY).is_file():
            keydst = "/tmp/pages_git_key"
            shutil.copyfile(GIT_SSH_KEY, keydst)
            os.chmod(keydst, 0o600)
            host_options = "-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/tmp/known_hosts"
            if GIT_KNOWN_HOSTS:
                known_hosts = Path(GIT_KNOWN_HOSTS).resolve(strict=True)
                if not known_hosts.is_file():
                    raise ValueError("GIT_KNOWN_HOSTS must be a readable known_hosts file")
                host_options = (
                    "-o StrictHostKeyChecking=yes "
                    f"-o UserKnownHostsFile={shlex.quote(str(known_hosts))}"
                )
            _git_ssh_command = f"ssh -i {shlex.quote(keydst)} -o IdentitiesOnly=yes {host_options}"
        if not (SITES_DIR / ".git").is_dir():
            _git("init", "-q")
            _git("remote", "add", "origin", GIT_REMOTE, check=False)
        _git("remote", "set-url", "origin", GIT_REMOTE, check=False)
        _git("config", "user.name", GIT_AUTHOR_NAME)
        _git("config", "user.email", GIT_AUTHOR_EMAIL)
        _git_exclude_images()
        _git("fetch", "--quiet", "origin", "main", check=False)
        if _has_origin_main():
            if _count_sites() == 0:
                _git("reset", "--hard", "origin/main")   # restore: empty volume
                log.info("restored sites from %s", GIT_REMOTE)
            else:
                _git("reset", "--mixed", "origin/main")   # adopt; volume authoritative
            _git("checkout", "--", "README.md", check=False)  # keep repo docs in tree
        # Stop tracking any image an older version committed (files stay on disk).
        _git("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--",
             *(f":(glob,icase)**/*.{e}" for e in GIT_EXCLUDE_EXTS), check=False)
        _git_ready = True
        log.info("git mirror ready (%s)", GIT_REMOTE)
        _git_sync("sync on startup")
    except Exception as exc:
        _git_ready = False
        log.warning("git setup failed; mirror disabled this run: %s", exc)


# --- MCP tools ------------------------------------------------------------

@mcp.tool()
def deploy_site(name: str, files: list[dict], replace: bool = True) -> dict:
    """Deploy a static site/artifact, served at https://<name>.pages.internal.white.fm/.

    name: lowercase DNS-label slug (a-z, 0-9, '-'), 1-63 chars. Becomes the site's
        subdomain, so it must also be a valid DNS label.
    files: list of {"path": "index.html", "content": "<...>", "encoding": "text"}.
        - path: relative path within the site (e.g. "index.html", "assets/app.js").
          Subdirectories are created automatically; "../" and absolute paths are rejected.
        - content: the file body.
        - encoding: "text" (default, utf-8) or "base64" for binary assets (images, fonts).
    replace: True (default) replaces the site with exactly these files; False merges
        the given files into an existing site (leaving other files in place).

    Put an index.html at the site root or the URL will 404. Returns {url, files, bytes}.
    """
    d = _site_dir(name)
    if not isinstance(files, list) or not files:
        raise ValueError("files must be a non-empty list of {path, content[, encoding]}")

    # Validate + decode everything before touching disk.
    staged: list[tuple[str, bytes]] = []
    total = 0
    for i, f in enumerate(files):
        if not isinstance(f, dict) or "path" not in f or "content" not in f:
            raise ValueError(f"files[{i}] must be an object with 'path' and 'content'")
        rel = f["path"]
        enc = (f.get("encoding") or "text").lower()
        if enc == "base64":
            try:
                data = base64.b64decode(f["content"], validate=True)
            except Exception as exc:
                raise ValueError(f"files[{i}] ({rel!r}): invalid base64: {exc}")
        elif enc == "text":
            if not isinstance(f["content"], str):
                raise ValueError(f"files[{i}] ({rel!r}): text content must be a string")
            data = f["content"].encode("utf-8")
        else:
            raise ValueError(f"files[{i}] ({rel!r}): encoding must be 'text' or 'base64'")
        _safe_member(SITES_DIR / name, rel)  # path-safety check (rejects traversal)
        total += len(data)
        staged.append((rel, data))

    if total > MAX_TOTAL_BYTES:
        raise ValueError(f"site too large: {total} bytes exceeds limit of {MAX_TOTAL_BYTES}")

    # Writable files hold data saved from the browser, so the live copy outlives
    # any redeploy: a deploy can seed one but never overwrite or remove it.
    live: dict[str, bytes] = {}
    if d.is_dir():
        for rel in _writable(d):
            p = _safe_member(d, rel)
            if p.is_file():
                live[rel] = p.read_bytes()
    staged = [(rel, data) for rel, data in staged if rel.strip("/") not in live]
    if replace:
        staged += list(live.items())

    SITES_DIR.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=SITES_DIR, prefix=f".{name}.tmp."))
    try:
        for rel, data in staged:
            target = _safe_member(staging, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        if replace:
            if d.exists():
                shutil.rmtree(d)
            staging.replace(d)
            staging = None  # consumed
        else:
            d.mkdir(parents=True, exist_ok=True)
            for rel, _ in staged:
                src = _safe_member(staging, rel)
                dst = _safe_member(d, rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    stats = _site_stats(name)
    if live:
        stats["preserved"] = sorted(live)
    if not (d / "index.html").is_file():
        stats["warning"] = "no index.html at the site root; the base URL will 404 until one exists"
    _git_sync(f"deploy {name}")
    return stats


@mcp.tool()
def list_sites() -> list[dict]:
    """List all hosted sites with their URL, file count, total size, and last-modified time."""
    if not SITES_DIR.exists():
        return []
    return [
        _site_stats(c.name)
        for c in sorted(SITES_DIR.iterdir())
        if c.is_dir() and SITE_NAME_RE.match(c.name)
    ]


@mcp.tool()
def get_site(name: str) -> dict:
    """Get a site's URL, stats, and the list of file paths it contains."""
    d = _site_dir(name)
    if not d.is_dir():
        raise ValueError(f"site {name!r} does not exist")
    stats = _site_stats(name)
    stats["paths"] = sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file())
    return stats


@mcp.tool()
def delete_site(name: str) -> dict:
    """Delete a hosted site and all of its files. Returns {name, deleted}."""
    d = _site_dir(name)
    existed = d.is_dir()
    if existed:
        shutil.rmtree(d)
        _git_sync(f"delete {name}")
    return {"name": name, "deleted": existed}


# --- static serving plane -------------------------------------------------

_BASE_HEAD_RE = re.compile(rb"<head[^>]*>", re.IGNORECASE)
_BASE_HTML_RE = re.compile(rb"<html[^>]*>", re.IGNORECASE)


def _inject_base(html: bytes, prefix: str) -> bytes:
    """Inject <base href="prefix"> so relative asset paths resolve under the site path."""
    if b"<base" in html[:4096].lower():
        return html
    tag = f'<base href="{prefix}">'.encode("utf-8")
    for pat in (_BASE_HEAD_RE, _BASE_HTML_RE):
        m = pat.search(html)
        if m:
            return html[: m.end()] + tag + html[m.end():]
    return tag + html


_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>pages</title>
<style>
  :root{
    --bg:#0a0c10; --panel:#141821; --panel2:#1a1f2b;
    --text:#e8edf4; --muted:#8b95a7; --ring:#283142;
    --accent:#6ea8fe; --accent2:#a78bfa; --ok:#3ddc84;
  }
  *{box-sizing:border-box}
  html,body{margin:0}
  body{
    min-height:100vh; color:var(--text);
    background:
      radial-gradient(1100px 520px at 50% -8%, #1b2438 0%, rgba(27,36,56,0) 60%),
      var(--bg);
    font:16px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    -webkit-font-smoothing:antialiased;
  }
  .wrap{max-width:62rem; margin:0 auto; padding:5.5rem 1.25rem 4rem}
  .brand{display:flex; align-items:center; gap:.7rem; font-size:1.7rem; font-weight:750; letter-spacing:-.03em}
  .glyph{width:1.5rem; height:1.5rem; border-radius:.45rem;
    background:linear-gradient(135deg,var(--accent),var(--accent2)); box-shadow:0 6px 18px rgba(110,168,254,.35)}
  .sub{color:var(--muted); margin-top:.5rem; font-size:.95rem}
  .count{color:var(--text); font-weight:600}
  .grid{display:grid; grid-template-columns:repeat(auto-fill,minmax(15.5rem,1fr)); gap:1rem; margin-top:2.4rem}
  .card{display:flex; flex-direction:column; gap:.45rem; padding:1.15rem 1.25rem;
    background:linear-gradient(180deg,var(--panel2),var(--panel));
    border:1px solid var(--ring); border-radius:1rem; text-decoration:none; color:inherit;
    transition:transform .16s ease, border-color .16s ease, box-shadow .16s ease}
  .card:hover{transform:translateY(-3px); border-color:var(--accent); box-shadow:0 12px 34px rgba(0,0,0,.4)}
  .name{display:flex; align-items:center; gap:.55rem; font-weight:650; font-size:1.06rem; letter-spacing:-.01em}
  .dot{width:.5rem; height:.5rem; border-radius:50%; background:var(--ok); box-shadow:0 0 0 4px rgba(61,220,132,.16)}
  .host{color:var(--muted); font:12.5px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace; word-break:break-all}
  .empty{color:var(--muted); padding:2.5rem; border:1px dashed var(--ring); border-radius:1rem; text-align:center}
  code{background:var(--panel2); border:1px solid var(--ring); border-radius:.4rem; padding:.1rem .35rem; font-size:.85em}
  footer{margin-top:3.5rem; padding-top:1.25rem; border-top:1px solid var(--ring); color:var(--muted); font-size:.82rem;
    display:flex; justify-content:space-between; flex-wrap:wrap; gap:.6rem}
</style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="brand"><span class="glyph"></span>pages</div>
      <div class="sub">self-hosted static sites &middot; <span class="count">__COUNT__</span> live</div>
    </header>
    <main class="grid">__GRID__</main>
    <footer><span>pages.internal.white.fm</span><span>white.fm</span></footer>
  </div>
</body>
</html>"""


def _listing() -> HTMLResponse:
    cards = []
    if SITES_DIR.exists():
        for c in sorted(SITES_DIR.iterdir()):
            if c.is_dir() and SITE_NAME_RE.match(c.name):
                url = _site_url(c.name)
                host = url.split("://", 1)[-1].rstrip("/")
                cards.append(
                    '<a class="card" href="' + url + '">'
                    '<span class="name"><span class="dot"></span>' + c.name + "</span>"
                    '<span class="host">' + host + "</span></a>"
                )
    grid = "".join(cards) or (
        '<p class="empty">No sites yet — deploy one with the <code>pages</code> MCP tool.</p>'
    )
    body = _INDEX_HTML.replace("__GRID__", grid).replace("__COUNT__", str(len(cards)))
    return HTMLResponse(body)


async def _serve(request: Request) -> Response:
    host = _req_host(request)
    raw = request.url.path
    site = _site_from_host(host)
    if site is None:
        # Apex zone root -> directory index. Anything else (other hosts, or a path
        # on the apex) is 404: sites live on subdomains, not under a path prefix.
        if host in SERVE_HOSTS and not raw.strip("/"):
            return _listing()
        return PlainTextResponse("not found", status_code=404)

    site_root = SITES_DIR / site
    if not site_root.is_dir():
        return PlainTextResponse("not found", status_code=404)

    rel = raw.strip("/")
    if not rel:
        target = site_root / "index.html"
    else:
        try:
            target = _safe_member(site_root, rel)
        except ValueError:
            return PlainTextResponse("bad request", status_code=400)
        if target.is_dir():
            if not raw.endswith("/"):
                return RedirectResponse(raw + "/", status_code=308)
            target = target / "index.html"

    if not target.is_file():
        return PlainTextResponse("not found", status_code=404)

    data = target.read_bytes()
    ctype, _ = mimetypes.guess_type(target.name)
    headers = {"Cache-Control": "no-cache"}
    if target.suffix.lower() in (".html", ".htm"):
        data = _inject_base(data, "/")
        ctype = "text/html; charset=utf-8"
    elif target.suffix.lower() == ".json" and rel in _writable(site_root):
        headers["ETag"] = _etag(data)
    return Response(
        content=data,
        media_type=ctype or "application/octet-stream",
        headers=headers,
    )


_write_lock = threading.Lock()


async def _write(request: Request) -> Response:
    """PUT a site's opted-in writable JSON file (see _writable)."""
    host = _req_host(request)
    site = _site_from_host(host)
    if site is None or not any(host.endswith("." + h) for h in WRITE_HOSTS):
        return PlainTextResponse("writes are not enabled on this host", status_code=403)
    site_root = SITES_DIR / site
    if not site_root.is_dir():
        return PlainTextResponse("not found", status_code=404)
    rel = request.url.path.strip("/")
    cap = _writable(site_root).get(rel)
    if cap is None:
        return PlainTextResponse("not a writable file", status_code=403)
    # Same-origin only: a page on another site must not write this one.
    origin = request.headers.get("origin")
    if origin and origin.split("://", 1)[-1].split(":")[0].lower() != host:
        return PlainTextResponse("cross-origin write refused", status_code=403)
    if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
        return PlainTextResponse("expected application/json", status_code=415)
    try:
        if int(request.headers.get("content-length") or 0) > cap:
            return PlainTextResponse(f"body exceeds {cap} bytes", status_code=413)
    except ValueError:
        return PlainTextResponse("bad content-length", status_code=400)
    body = await request.body()
    if len(body) > cap:
        return PlainTextResponse(f"body exceeds {cap} bytes", status_code=413)
    try:
        json.loads(body)
    except ValueError:
        return PlainTextResponse("body is not valid JSON", status_code=400)

    target = _safe_member(site_root, rel)
    with _write_lock:
        current = target.read_bytes() if target.is_file() else None
        if_match = request.headers.get("if-match")
        if if_match and if_match.strip() != "*":
            if current is None or if_match.strip() != _etag(current):
                headers = {"ETag": _etag(current)} if current is not None else {}
                return PlainTextResponse("file changed since it was read", status_code=412, headers=headers)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    etag = _etag(body)
    log.info("write %s/%s (%d bytes)", site, rel, len(body))
    # commit after responding: a git push can take seconds
    return JSONResponse(
        {"ok": True, "path": rel, "bytes": len(body)},
        headers={"ETag": etag},
        background=BackgroundTask(_git_sync, f"update {site}/{rel}"),
    )


async def _healthz(_request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


class Gate(BaseHTTPMiddleware):
    """Host-based plane split + bearer auth for the control plane."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path == "/healthz":
            return await call_next(request)
        host = _req_host(request)
        is_mcp = path == "/mcp" or path.startswith("/mcp/")
        if is_mcp:
            # Never expose the control plane on a content host — but the MCP host
            # itself can match a serve-host suffix (e.g. pages-mcp.internal.white.fm
            # ends with .white.fm when white.fm is in SERVE_HOST), so exempt it.
            if host != MCP_HOST and _is_serve_host(host):
                return PlainTextResponse("not found", status_code=404)
            if not _token_ok(request.headers.get("authorization", "")):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return await call_next(request)
        if host == MCP_HOST:  # keep the control-plane host free of served content
            return PlainTextResponse("not found", status_code=404)
        return await call_next(request)


app = mcp.streamable_http_app()
app.add_middleware(Gate)
app.router.routes.append(Route("/healthz", _healthz, methods=["GET"]))
app.router.routes.append(Route("/{path:path}", _serve, methods=["GET", "HEAD"]))
app.router.routes.append(Route("/{path:path}", _write, methods=["PUT"]))


if __name__ == "__main__":
    import uvicorn

    SITES_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO)
    git_setup()
    uvicorn.run(app, host="0.0.0.0", port=PORT)
