"""Allow-listed, recorded web tools for composed tool episodes.

Provides ``web_fetch(url)`` and ``web_search(query)`` to a composed ``tools``
interaction:

    "interaction": {
        "type": "tools",
        "web": {
            "mode": "record",               # record | replay | live
            "allowlist": ["example.com", "*.wikipedia.org"],
            "search_backend_env": "DYNBENCH_SEARCH_URL",  # optional
            "timeout_sec": 10,
            "max_bytes": 2000000
        }
    }

Hosts are denied by default, private/loopback/link-local/reserved addresses are
blocked (both literal IPs and DNS resolutions), and redirects are validated
before being followed.  In ``record`` mode every response body is stored
content-addressed under ``<state>/web-evidence/bodies/<sha256>`` and each
request record under ``records/<request_key>.json``; ``replay`` mode serves only
recorded responses without touching the network.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import time
import urllib.error
from pathlib import Path
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

KEPT_HEADERS = {"content-type", "etag", "last-modified"}
_SECRET_QUERY_KEYS = re.compile(r"(api[_-]?key|token|secret|password|passwd|auth|key|access[_-]?token)$", re.I)


def _redact_url_secrets(url: str) -> str:
    """Strip secret-bearing query parameter values before writing URLs to disk or journals."""
    try:
        parsed = urlparse(url)
        if not parsed.query:
            return url
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        redacted = [(k, "***" if _SECRET_QUERY_KEYS.search(k) else v) for k, v in pairs]
        return urlunparse(parsed._replace(query=urlencode(redacted)))
    except ValueError:
        return url


def _is_disallowed_ip(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _is_disallowed_ip(str(mapped)):
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _host_allowed(url: str, host: str, allowlist: list[str]) -> bool:
    host_l = host.lower()
    parsed_url = urlparse(url)
    for raw in allowlist:
        pattern = str(raw).strip().lower()
        if not pattern:
            continue
        if "://" in pattern:
            p = urlparse(pattern)
            if p.scheme != parsed_url.scheme.lower() or (p.hostname or "") != host_l:
                continue
            if p.port is not None and p.port != parsed_url.port:
                continue
            prefix = p.path.rstrip("/")
            if not prefix:
                return True
            target_path = parsed_url.path or "/"
            if target_path == prefix or target_path.startswith(prefix + "/"):
                return True
        elif pattern.startswith("*."):
            suffix = pattern[1:]  # ".example.com"
            if host_l.endswith(suffix) and len(host_l) > len(suffix):
                return True
        elif host_l == pattern:
            return True
    return False


def _html_to_text(raw: str) -> str:
    text = re.sub(r"<script[^>]*>.*?</script>|<style[^>]*>.*?</style>", " ", raw, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


class _SafeRedirects(HTTPRedirectHandler):
    def __init__(self, host: WebHost):
        super().__init__()
        self.host = host

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.host._check_url(newurl, resolve_dns=True)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class WebHost:
    """Tool host implementing ``tools`` / ``call`` / ``state`` for controlled web egress."""

    def __init__(self, config: dict, state_dir: Path):
        self.cfg = dict(config)
        self.mode = self.cfg.get("mode", "record")
        if self.mode not in {"record", "replay", "live"}:
            raise ValueError("web mode must be record, replay, or live")
        self.root = Path(state_dir) / "web-evidence"
        self.records_dir = self.root / "records"
        self.bodies_dir = self.root / "bodies"
        self.records_dir.mkdir(parents=True, exist_ok=True)
        self.bodies_dir.mkdir(parents=True, exist_ok=True)
        self.index: dict[str, dict] = {}
        self.episode_records: list[dict] = []
        for path in sorted(self.records_dir.glob("*.json")):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                self.index[doc["request_key"]] = doc
            except (OSError, ValueError, KeyError):
                continue

    def _check_url(self, url: str, *, resolve_dns: bool) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("only http(s) URLs are allowed")
        host = parsed.hostname
        allowlist = self.cfg.get("allowlist") or []
        if not _host_allowed(url, host, allowlist):
            raise ValueError("URL host is not allow-listed")
        if self.cfg.get("allow_private_for_tests"):
            return
        try:
            if _is_disallowed_ip(host):
                raise ValueError("private or local address denied")
            return
        except ValueError as exc:
            if "denied" in str(exc):
                raise
        if not resolve_dns:
            return
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                       type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"host resolution failed: {exc}") from exc
        for info in infos:
            if _is_disallowed_ip(info[4][0]):
                raise ValueError("private or local address denied")

    def _request(self, url: str, method: str = "GET") -> dict:
        key = hashlib.sha256(f"{method} {url}".encode("utf-8")).hexdigest()
        try:
            self._check_url(url, resolve_dns=(self.mode != "replay"))
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        safe_url = _redact_url_secrets(url)
        if self.mode == "replay":
            rec = self.index.get(key)
            if rec is None:
                return {"ok": False, "error": f"no recorded response for request: {safe_url}"}
            ev = rec["evidence"]
            self.episode_records.append({"request_key": key, "url": safe_url, "body_sha256": ev["body_sha256"], "mode": "replay"})
            return {"ok": True, "result": rec["text"], "evidence": ev}

        req = Request(url, method=method, headers={"User-Agent": "dynbench/1"})
        timeout = float(self.cfg.get("timeout_sec", 10))
        max_bytes = int(self.cfg.get("max_bytes", 2_000_000))
        try:
            opener = build_opener(_SafeRedirects(self))
            with opener.open(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                self._check_url(final_url, resolve_dns=True)
                body = resp.read(max_bytes)
                status = resp.status
                headers = {k: v for k, v in resp.headers.items() if k.lower() in KEPT_HEADERS}
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, TimeoutError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and getattr(exc, "fp", None) is not None:
                exc.close()
            err_msg = str(exc).replace(url, safe_url)
            return {"ok": False, "error": err_msg[:300]}

        digest = hashlib.sha256(body).hexdigest()
        text = _html_to_text(body.decode("utf-8", "replace"))
        safe_final = _redact_url_secrets(final_url)
        evidence = {
            "method": method,
            "url": safe_url,
            "final_url": safe_final,
            "status": status,
            "headers": headers,
            "timestamp": time.time(),
            "body_sha256": digest,
        }
        record = {"request_key": key, "text": text, "evidence": evidence}
        if self.mode == "record":
            import threading
            tag = f"{os.getpid()}.{threading.get_ident()}"
            body_path = self.bodies_dir / digest
            if not body_path.exists():
                tmp_b = self.bodies_dir / f".{digest}.{tag}.tmp"
                try:
                    tmp_b.write_bytes(body)
                    os.replace(tmp_b, body_path)
                except BaseException:
                    tmp_b.unlink(missing_ok=True)
                    raise
            rec_path = self.records_dir / f"{key}.json"
            tmp_r = self.records_dir / f".{key}.{tag}.tmp"
            try:
                tmp_r.write_text(json.dumps(record, indent=2), encoding="utf-8")
                os.replace(tmp_r, rec_path)
            except BaseException:
                tmp_r.unlink(missing_ok=True)
                raise
            self.index[key] = record
        self.episode_records.append({"request_key": key, "url": safe_url, "body_sha256": digest, "mode": self.mode})
        return {"ok": True, "result": text, "evidence": evidence}

    def request(self, msg: dict) -> dict:
        op = msg.get("op")
        if op == "tools":
            return {
                "tools": [
                    {
                        "name": "web_fetch",
                        "description": "Fetch an allow-listed web page",
                        "parameters": {
                            "type": "object",
                            "properties": {"url": {"type": "string"}},
                            "required": ["url"],
                        },
                    },
                    {
                        "name": "web_search",
                        "description": "Search the configured search backend",
                        "parameters": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                            "required": ["query"],
                        },
                    },
                ]
            }
        if op == "call":
            name = msg.get("name")
            args = msg.get("arguments") or {}
            if name == "web_fetch":
                url = args.get("url")
                if not isinstance(url, str) or not url:
                    return {"ok": False, "error": "web_fetch requires a url string"}
                return self._request(url)
            if name == "web_search":
                query = args.get("query")
                if not isinstance(query, str) or not query:
                    return {"ok": False, "error": "web_search requires a query string"}
                env_name = self.cfg.get("search_backend_env")
                backend = os.environ.get(env_name) if env_name else None
                if not backend:
                    return {"ok": False, "error": "no search backend configured"}
                sep = "&" if "?" in backend else "?"
                return self._request(f"{backend}{sep}q={quote_plus(query)}")
            return {"ok": False, "error": f"unknown tool: {name}"}
        if op == "state":
            return {
                "state": {
                    "evidence_dir": str(self.root),
                    "requests": len(self.episode_records),
                    "records": list(self.episode_records),
                }
            }
        return {"ok": False, "error": f"unknown op: {op}"}

    def close(self) -> None:
        pass
