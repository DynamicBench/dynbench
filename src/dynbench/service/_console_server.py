"""HTTP server, ETag caching, static site builder, and CLI server entry for ``dynbench console``."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, quote, unquote, urlparse

from ._console_common import BASE, _mtime

FALLBACK = """<!doctype html><meta charset="utf-8"><title>DynBench console</title>
<body style="font:15px/1.6 system-ui;margin:3rem auto;max-width:40rem">
<h1>DynBench console</h1><p>The site is not built (<code>site/dist</code> is missing), so only the JSON API is
available. Build it with <code>cd site &amp;&amp; npm ci &amp;&amp; npm run build</code>, or run
<code>dynbench console</code> without <code>--no-build</code>.</p>
<ul><li><a href="/api/overview">/api/overview</a></li><li><a href="/api/benchmarks">/api/benchmarks</a></li>
<li><a href="/api/dispatch">/api/dispatch</a></li><li><a href="/api/runs">/api/runs</a></li>
<li><a href="/api/plan">/api/plan</a></li></ul></body>"""

_JSON_MIME = "application/json; charset=utf-8"
_MEDIA_ERR_CODES = ((PermissionError, 403), (ValueError, 413), (LookupError, 404))


def _etag_for(payload: object) -> str:
    """Stable content ETag for a JSON payload, ignoring volatile top-level ``generated_at``."""
    stable = {k: v for k, v in payload.items() if k != "generated_at"} if isinstance(payload, dict) else payload
    raw = json.dumps(stable, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return f'"{hashlib.sha256(raw).hexdigest()[:16]}"'


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    target = etag.removeprefix("W/").strip()
    return any((tok := part.strip()) == "*" or tok.removeprefix("W/").strip() == target for part in header.split(","))


def make_handler(console, dist: Path, *, initial_task: str | None = None):
    dist = dist.resolve()
    default_redirect = BASE + "sota-fail/?task=" + quote(initial_task, safe="") if initial_task else BASE + "console/"

    class Handler(BaseHTTPRequestHandler):
        server_version = "dynbench-console"

        def log_message(self, *args):  # quiet: the console polls every few seconds
            pass

        def _send(self, code: int, body: bytes, kind: str, extra: dict | None = None):
            self.send_response(code)
            if code != 304:
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD" and code != 304:
                self.wfile.write(body)

        def _send_json_error(self, code: int, msg: str):
            body = json.dumps({"error": console._red(msg)}, ensure_ascii=False).encode("utf-8")
            return self._send(code, body, _JSON_MIME, {"Cache-Control": "no-store"})

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/api" or url.path.startswith("/api/"):
                parts = [unquote(p) for p in url.path.strip("/").split("/")][1:]
                query = parse_qs(url.query)
                if len(parts) == 3 and parts[0] == "benchmarks" and parts[2] == "media":
                    rel = (query.get("path") or [""])[0]
                    cid_param = (query.get("catalog_id") or [""])[0] or None
                    try:
                        data, mime = console.benchmark_media(parts[1], rel, catalog_id=cid_param)
                        return self._send(200, data, mime, {"Cache-Control": "no-store"})
                    except Exception as error:
                        for exc_type, status_code in _MEDIA_ERR_CODES:
                            if isinstance(error, exc_type):
                                return self._send_json_error(status_code, str(error))
                        return self._send_json_error(500, f"{type(error).__name__}: {error}")
                try:
                    code, payload = console.route(url.path, query)
                except Exception as error:  # keep serving; report the error as JSON
                    code, payload = 500, {"error": console._red(f"{type(error).__name__}: {error}")}
                if code == 200:
                    etag = _etag_for(payload)
                    headers = {"Cache-Control": "no-cache", "ETag": etag}
                    if _etag_matches(self.headers.get("If-None-Match"), etag):
                        return self._send(304, b"", _JSON_MIME, headers)
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    return self._send(200, body, _JSON_MIME, headers)
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                return self._send(code, body, _JSON_MIME, {"Cache-Control": "no-store"})
            if url.path in ("/", "", BASE.rstrip("/"), "/DynBench", "/DynBench/") or url.path.startswith("/DynBench/"):
                return self._send(302, b"", "text/plain", {"Location": default_redirect})
            if not dist.is_dir():
                return self._send(200, FALLBACK.encode(), "text/html; charset=utf-8")
            self._static(url.path)

        def _static(self, path: str):
            if not path.startswith(BASE):
                return self._send(302, b"", "text/plain", {"Location": BASE + "console/"})
            relative = unquote(path[len(BASE):])
            target = (dist / relative).resolve()
            if dist != target and dist not in target.parents:
                return self._send(403, b"forbidden", "text/plain")
            if target.is_dir():
                if not path.endswith("/"):
                    return self._send(301, b"", "text/plain", {"Location": path + "/"})
                target = (target / "index.html").resolve()
                if dist != target and dist not in target.parents:
                    return self._send(403, b"forbidden", "text/plain")
            if not target.is_file():
                missing = dist / "404.html"
                body = missing.read_bytes() if missing.is_file() else b"not found"
                return self._send(404, body, "text/html; charset=utf-8")
            kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if kind.startswith("text/") or kind in ("application/javascript", "application/json", "image/svg+xml"):
                kind += "; charset=utf-8"
            self._send(200, target.read_bytes(), kind, {"Cache-Control": "no-cache"})

        def _refuse(self):
            self._send(405, b'{"error": "read-only console"}', "application/json", {"Allow": "GET, HEAD"})

        do_POST = do_PUT = do_DELETE = do_PATCH = _refuse

    return Handler


def site_is_stale(site: Path) -> bool:
    """True when site/dist is missing or older than the console sources and the repository data it embeds."""
    index = site / "dist" / "console" / "index.html"
    built = _mtime(index)
    if built is None:
        return True
    watched = [site / "src", site.parent / "configs" / "benchmarks", site.parent / "docs" / "roadmap"]
    for folder in watched:
        for path in folder.rglob("*") if folder.is_dir() else []:
            if path.is_file() and "data" not in path.relative_to(site.parent).parts[:3] and (_mtime(path) or 0) > built:
                return True
    return False


def build_site(site: Path, log=print) -> bool:
    """``npm ci`` (if needed) and ``npm run build`` in site/; False when npm is missing or the build fails."""
    from shutil import which
    npm = which("npm")
    if not npm:
        log("console: npm not found; serving the API only (install Node 22+ to build the site)")
        return False
    if not (site / "node_modules").is_dir():
        log("console: installing site dependencies (npm ci) ...")
        if subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=site).returncode != 0:
            return False
    log("console: building the site (npm run build) ...")
    return subprocess.run([npm, "run", "build"], cwd=site, stdout=subprocess.DEVNULL).returncode == 0


def serve(console, host: str = "127.0.0.1", port: int = 4330, dist: Path | None = None,
          ready: Callable[[ThreadingHTTPServer], None] | None = None,
          initial_task: str | None = None) -> None:
    dist = dist or console.root / "site" / "dist"
    server = ThreadingHTTPServer((host, port), make_handler(console, dist, initial_task=initial_task))
    server.daemon_threads = True
    if ready:
        ready(server)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
