"""Reusable P0 open-web and visual retrieval tool primitive for DynBench agents.

Provides four standardized, security-hardened tools compatible with
``APIModelAdapter.chat(..., tools=...)`` (OpenAI Chat, OpenAI Responses, and
Anthropic Messages via ``wire_tools``):

1. ``web_search(query, max_results=5)`` -- pluggable search backend (injectable
   callable or env-configured Tavily / Serper / Brave / custom JSON endpoint)
   with ``blocked_references`` filtering and bounded output.
2. ``web_fetch(url, max_chars=12000)`` -- safe HTML-to-text / plain-text
   fetcher with strict SSRF protection, ``NoDowngradeRedirect``,
   ``blocked_references`` enforcement, and bounded response size.
3. ``pdf_extract(source, pages=None, max_chars=12000)`` -- extracts text/tables
   from a workspace-confined local PDF (with path-traversal protection) or an
   allowed HTTP(S) PDF URL using ``pypdf`` / ``fitz`` (PyMuPDF) with graceful
   fallback if neither library is installed.
4. ``crop_and_zoom(image_path, bbox, scale=2.0)`` -- deterministic PIL crop
   (normalized ``0..1`` or pixel coordinates) and high-resolution upscale
   returning a bounded base64 PNG data URI.

Security invariants:
- Offline-safe by default (``allow_network=False`` unless explicitly enabled
  via ``allow_network=True`` or ``DYNBENCH_ALLOW_LIVE_WEB=1``).
- Strict SSRF guard blocking private, loopback, link-local, metadata,
  unspecified, multicast, reserved, IPv4-mapped IPv6, obfuscated IPv4 literals,
  ``localhost`` / internal hostnames, and non-``http``/``https`` schemes.
- ``NoDowngradeRedirect`` blocks HTTPS -> HTTP downgrades, validates every
  redirect target against SSRF + ``blocked_references``, and strips
  ``Authorization`` (and ``Proxy-Authorization`` / ``Cookie``) on cross-host
  redirects.
- Pointer-only audit log (counts, hashes, redacted targets; never raw secrets).
"""
from __future__ import annotations

import base64
import hashlib
import html
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

ENV_ALLOW_LIVE_WEB = "DYNBENCH_ALLOW_LIVE_WEB"

DEFAULT_MAX_SEARCH_RESULTS = 5
MAX_SEARCH_RESULTS_CAP = 20
DEFAULT_MAX_FETCH_CHARS = 12_000
MAX_FETCH_CHARS_CAP = 50_000
DEFAULT_MAX_PDF_CHARS = 12_000
MAX_PDF_CHARS_CAP = 50_000
DEFAULT_CROP_SCALE = 2.0
MIN_CROP_SCALE = 0.25
MAX_CROP_SCALE = 8.0
DEFAULT_TIMEOUT_SEC = 15.0
DEFAULT_MAX_FETCH_BYTES = 2_000_000
DEFAULT_MAX_PDF_BYTES = 50_000_000
DEFAULT_MAX_IMAGE_DIM = 2048
DEFAULT_MAX_IMAGE_BYTES = 2_000_000
DEFAULT_MAX_REDIRECTS = 5

_BLOCKED_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)

_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
})

_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
)

_SECRET_QUERY_KEYS = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|auth|key|access[_-]?token|sig|signature)$",
    re.I,
)
_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|br|tr|li|h[1-6]|section|article|blockquote|pre|table)\b[^>]*>", re.I)
_NOISE_TAG_RE = re.compile(
    r"<(?:script|style|noscript|svg)\b[^>]*>.*?</(?:script|style|noscript|svg)>|<!--.*?-->",
    re.S | re.I,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SCHEME_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


class WebToolSecurityError(ValueError):
    """Base error for SSRF, redirect, blocked-reference, or path-traversal denials."""

    error_code: str = "security_blocked"


class SSRFBlockedError(WebToolSecurityError):
    """Raised when a URL targets a forbidden scheme, host, or non-public IP."""

    error_code: str = "ssrf_blocked"


class RedirectDowngradeError(WebToolSecurityError):
    """Raised when an HTTP redirect attempts to downgrade HTTPS to HTTP."""

    error_code: str = "redirect_downgrade"


class BlockedReferenceError(WebToolSecurityError):
    """Raised when a URL or redirect target matches the task's blocked_references policy."""

    error_code: str = "blocked_reference"


class PathTraversalError(WebToolSecurityError):
    """Raised when a local file path escapes the configured workspace root."""

    error_code: str = "path_traversal_blocked"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def redact_url_secrets(url: str) -> str:
    """Strip secret-bearing query parameter values and userinfo before returning or logging URLs."""
    if not isinstance(url, str):
        return ""
    try:
        parsed = urllib.parse.urlparse(url)
        netloc = parsed.netloc
        if "@" in netloc:
            _, hostpart = netloc.rsplit("@", 1)
            netloc = hostpart
        query = parsed.query
        if query:
            pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
            redacted = [(k, "***" if _SECRET_QUERY_KEYS.search(k) else v) for k, v in pairs]
            query = urllib.parse.urlencode(redacted)
        return urllib.parse.urlunparse(parsed._replace(netloc=netloc, query=query))
    except ValueError:
        return "<invalid-url>"


def is_blocked_ip(addr: str) -> bool:
    """Return True if ``addr`` is private, loopback, link-local, metadata, multicast, reserved, or unspecified."""
    clean = str(addr).strip().split("%", 1)[0]
    ip = ipaddress.ip_address(clean)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None and is_blocked_ip(str(ip.ipv4_mapped)):
            return True
        if ip.sixtofour is not None and is_blocked_ip(str(ip.sixtofour)):
            return True
        if ip.teredo is not None:
            client, server = ip.teredo
            if is_blocked_ip(str(client)) or is_blocked_ip(str(server)):
                return True
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return any(ip in net for net in _BLOCKED_NETWORKS)


def _try_parse_ip_literal(host: str) -> str | None:
    """Parse standard IPv4/IPv6 or legacy/obfuscated IPv4 literals (decimal, hex, octal, shorthand)."""
    clean = host.strip().strip("[]").split("%", 1)[0]
    if not clean:
        return None
    try:
        return str(ipaddress.ip_address(clean))
    except ValueError:
        pass
    # Catch decimal (2130706433), hex (0x7f000001), octal (0177.0.0.1), and shorthand (127.1) IPv4 literals.
    if re.fullmatch(r"[0-9a-fA-FxX.]+", clean):
        try:
            return socket.inet_ntoa(socket.inet_aton(clean))
        except OSError:
            pass
    return None


def validate_url(
    url: str,
    *,
    resolve_dns: bool = False,
    dns_resolver: Callable[[str, int], Iterable[str]] | None = None,
) -> str:
    """Validate that ``url`` uses HTTP(S) and does not target local/private/metadata hosts or IPs."""
    if not isinstance(url, str) or not url.strip():
        raise SSRFBlockedError("URL must be a non-empty string")
    raw = url.strip()
    if any(ch in raw for ch in ("\r", "\n", "\x00", "\t")):
        raise SSRFBlockedError("URL contains control characters")
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError as exc:
        raise SSRFBlockedError(f"malformed URL: {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise SSRFBlockedError(f"unsupported URL scheme {scheme!r}; only http and https are allowed")
    if parsed.username is not None or parsed.password is not None:
        raise SSRFBlockedError("URL userinfo credentials are forbidden")
    host = parsed.hostname
    if not host:
        raise SSRFBlockedError("URL is missing a hostname")

    host_norm = host.strip().rstrip(".").lower()
    if not host_norm:
        raise SSRFBlockedError("URL is missing a hostname")
    if host_norm in _BLOCKED_HOSTNAMES or any(host_norm.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES):
        raise SSRFBlockedError(f"blocked local/internal hostname: {host_norm}")

    ip_literal = _try_parse_ip_literal(host_norm)
    if ip_literal is not None:
        if is_blocked_ip(ip_literal):
            raise SSRFBlockedError(f"blocked non-public IP address: {ip_literal}")
        return raw

    if not resolve_dns:
        return raw

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        if dns_resolver is not None:
            resolved_ips = list(dns_resolver(host_norm, port))
        else:
            infos = socket.getaddrinfo(host_norm, port, type=socket.SOCK_STREAM)
            resolved_ips = [info[4][0] for info in infos if info and info[4]]
    except (socket.gaierror, OSError) as exc:
        raise SSRFBlockedError(f"DNS resolution failed for {host_norm}: {exc}") from exc

    if not resolved_ips:
        raise SSRFBlockedError(f"DNS resolution returned no addresses for {host_norm}")
    for addr in resolved_ips:
        try:
            if is_blocked_ip(addr):
                raise SSRFBlockedError(f"hostname {host_norm} resolved to blocked IP {addr}")
        except ValueError as exc:
            raise SSRFBlockedError(f"invalid resolved IP {addr!r}: {exc}") from exc
    return raw


def _normalize_domain(raw: str) -> str:
    text = str(raw).strip().lower()
    if not text:
        return ""
    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        text = (parsed.hostname or "").lower()
    text = text.lstrip("*.").rstrip(".")
    return text


def _normalize_url_parts(url: str) -> tuple[str, str, tuple[tuple[str, str], ...]] | None:
    """Normalize a URL into ``(host, path, sorted_query_items)`` (scheme-agnostic, default-port stripped)."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except ValueError:
        return None
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return None
    path = urllib.parse.unquote(parsed.path or "/")
    path = re.sub(r"/{2,}", "/", path)
    if len(path) > 1:
        path = path.rstrip("/")
    query_pairs = tuple(sorted(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)))
    return host, path, query_pairs


def _normalize_title(raw: str) -> str:
    text = re.sub(r"\s+", " ", str(raw or "").strip().lower())
    return text.strip(" \"'`.,:;!?()[]{}")


@dataclass(frozen=True)
class BlockedReferencePolicy:
    """Per-task blocked-reference guard (e.g. DeepResearch-Bench-II ``blocked_references``)."""

    blocked_urls: tuple[str, ...] = ()
    blocked_domains: tuple[str, ...] = ()
    blocked_titles: tuple[str, ...] = ()

    @classmethod
    def from_spec(
        cls,
        blocked_references: Any = None,
        *,
        blocked_urls: Iterable[str] = (),
        blocked_domains: Iterable[str] = (),
        blocked_titles: Iterable[str] = (),
    ) -> BlockedReferencePolicy:
        urls: list[str] = [str(u).strip() for u in (blocked_urls or ()) if str(u).strip()]
        domains: list[str] = [_normalize_domain(d) for d in (blocked_domains or ()) if _normalize_domain(d)]
        titles: list[str] = [_normalize_title(t) for t in (blocked_titles or ()) if _normalize_title(t)]

        def _ingest(obj: Any) -> None:
            if obj is None:
                return
            if isinstance(obj, cls):
                urls.extend(obj.blocked_urls)
                domains.extend(obj.blocked_domains)
                titles.extend(obj.blocked_titles)
                return
            if isinstance(obj, str):
                text = obj.strip()
                if not text:
                    return
                try:
                    parsed = json.loads(text)
                except ValueError:
                    return
                _ingest(parsed)
                return
            if isinstance(obj, list):
                for item in obj:
                    _ingest(item)
                return
            if isinstance(obj, dict):
                for key in ("urls", "blocked_urls"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        urls.append(val.strip())
                    elif isinstance(val, list):
                        urls.extend(str(u).strip() for u in val if str(u).strip())
                if isinstance(obj.get("url"), str) and obj["url"].strip():
                    urls.append(obj["url"].strip())
                for key in ("domains", "blocked_domains"):
                    val = obj.get(key)
                    if isinstance(val, str) and _normalize_domain(val):
                        domains.append(_normalize_domain(val))
                    elif isinstance(val, list):
                        domains.extend(_normalize_domain(d) for d in val if _normalize_domain(d))
                for key in ("titles", "blocked_titles"):
                    val = obj.get(key)
                    if isinstance(val, str) and _normalize_title(val):
                        titles.append(_normalize_title(val))
                    elif isinstance(val, list):
                        titles.extend(_normalize_title(t) for t in val if _normalize_title(t))
                if isinstance(obj.get("title"), str) and _normalize_title(obj["title"]):
                    titles.append(_normalize_title(obj["title"]))

        _ingest(blocked_references)
        return cls(
            blocked_urls=tuple(dict.fromkeys(urls)),
            blocked_domains=tuple(dict.fromkeys(domains)),
            blocked_titles=tuple(dict.fromkeys(titles)),
        )

    @property
    def is_empty(self) -> bool:
        return not (self.blocked_urls or self.blocked_domains or self.blocked_titles)

    def check_url(self, url: str) -> str | None:
        """Return a reason string if ``url`` matches any blocked domain or blocked URL, else None."""
        target = _normalize_url_parts(url)
        if target is None:
            return None
        t_host, t_path, t_query = target
        for dom in self.blocked_domains:
            if t_host == dom or t_host.endswith("." + dom):
                return f"URL host {t_host!r} matches blocked domain {dom!r}"
        t_query_set = set(t_query)
        for raw_blocked in self.blocked_urls:
            b_parts = _normalize_url_parts(raw_blocked)
            if b_parts is None:
                continue
            b_host, b_path, b_query = b_parts
            if t_host != b_host:
                continue
            path_match = (
                b_path == "/"
                or t_path == b_path
                or t_path.startswith(b_path + "/")
            )
            if not path_match:
                continue
            if b_query and not set(b_query).issubset(t_query_set):
                continue
            return "URL matches blocked reference"
        return None

    def is_url_blocked(self, url: str) -> bool:
        return self.check_url(url) is not None

    def check_title(self, title: str, *, snippet: str = "") -> str | None:
        """Return a reason string if ``title`` (or ``snippet`` for long titles) matches a blocked title."""
        if not self.blocked_titles:
            return None
        norm_title = _normalize_title(title)
        norm_snippet = _normalize_title(snippet)
        for blocked in self.blocked_titles:
            if not blocked:
                continue
            if norm_title:
                if norm_title == blocked:
                    return "result title matches blocked reference title"
                if len(blocked) >= 4 and blocked in norm_title:
                    return "result title contains blocked reference title"
            if norm_snippet and len(blocked) >= 12 and blocked in norm_snippet:
                return "result snippet contains blocked reference title"
        return None

    def check_search_result(self, result: dict[str, Any]) -> str | None:
        url = str(result.get("url") or "")
        if url:
            url_reason = self.check_url(url)
            if url_reason is not None:
                return url_reason
        title = str(result.get("title") or "")
        snippet = str(result.get("snippet") or result.get("content") or "")
        return self.check_title(title, snippet=snippet)

    def filter_search_results(self, results: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        kept: list[dict[str, Any]] = []
        blocked = 0
        for item in results:
            if not isinstance(item, dict):
                continue
            if self.check_search_result(item) is not None:
                blocked += 1
                continue
            kept.append(item)
        return kept, blocked


class NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """HTTP redirect handler enforcing no HTTPS->HTTP downgrade, SSRF/blocked checks, and cross-host auth strip."""

    def __init__(
        self,
        *,
        url_validator: Callable[[str], Any] | None = None,
        blocked_policy: BlockedReferencePolicy | None = None,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
    ) -> None:
        super().__init__()
        self.url_validator = url_validator
        self.blocked_policy = blocked_policy
        self.max_redirects = max(0, int(max_redirects))

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hops = int(getattr(req, "_dynbench_redirect_hops", 0))
        if hops >= self.max_redirects:
            raise WebToolSecurityError(f"redirect limit exceeded ({self.max_redirects})")

        resolved_url = urllib.parse.urljoin(req.full_url, newurl)
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(resolved_url)
        old_scheme = old_p.scheme.lower()
        new_scheme = new_p.scheme.lower()

        if new_scheme not in ("http", "https"):
            raise SSRFBlockedError(f"refusing redirect to unsupported scheme {new_scheme!r}")
        if old_scheme == "https" and new_scheme != "https":
            raise RedirectDowngradeError(f"refusing HTTPS downgrade redirect to {new_scheme}://")

        if self.url_validator is not None:
            self.url_validator(resolved_url)
        if self.blocked_policy is not None:
            reason = self.blocked_policy.check_url(resolved_url)
            if reason is not None:
                raise BlockedReferenceError(reason)

        next_req = super().redirect_request(req, fp, code, msg, headers, resolved_url)
        if next_req is not None:
            next_req._dynbench_redirect_hops = hops + 1  # type: ignore[attr-defined]
            if new_p.netloc.lower() != old_p.netloc.lower():
                for hdr_name in ("Authorization", "Proxy-Authorization", "Cookie"):
                    next_req.remove_header(hdr_name)
                    # Also scrub any case-variant keys directly from internal header maps.
                    for mapping in (next_req.headers, next_req.unredirected_hdrs):
                        for existing in [k for k in list(mapping) if k.lower() == hdr_name.lower()]:
                            mapping.pop(existing, None)
        return next_req


def html_to_text(raw: str) -> str:
    """Convert raw HTML into bounded, readable plain text."""
    text = _NOISE_TAG_RE.sub(" ", raw)
    text = _BLOCK_TAG_RE.sub("\n", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    compact = "\n".join(line for line in lines if line)
    return compact.strip()


def _parse_page_selection(pages: Any, total_pages: int) -> list[int]:
    """Parse 1-based page numbers (list[int], int, or range string like '1-3,5') into sorted 0-based indices."""
    if pages is None:
        return list(range(total_pages))
    selected: list[int] = []
    if isinstance(pages, int) and not isinstance(pages, bool):
        if 1 <= pages <= total_pages:
            selected.append(pages - 1)
    elif isinstance(pages, str):
        for token in pages.split(","):
            part = token.strip()
            if not part:
                continue
            if "-" in part:
                a_str, _, b_str = part.partition("-")
                start = int(a_str.strip())
                end = int(b_str.strip())
                if start > end:
                    start, end = end, start
                for p in range(max(1, start), min(total_pages, end) + 1):
                    selected.append(p - 1)
            else:
                p = int(part)
                if 1 <= p <= total_pages:
                    selected.append(p - 1)
    elif isinstance(pages, (list, tuple)):
        for item in pages:
            if isinstance(item, bool):
                raise ValueError("page numbers must be integers")
            p = int(item)
            if 1 <= p <= total_pages:
                selected.append(p - 1)
    else:
        raise ValueError(f"unsupported pages specification: {type(pages).__name__}")
    return list(dict.fromkeys(selected))


def _extract_pdf_bytes(
    data: bytes,
    *,
    pages: Any = None,
    max_chars: int = DEFAULT_MAX_PDF_CHARS,
    prefer_backend: str | None = None,
) -> dict[str, Any]:
    """Extract text and tables from raw PDF bytes using PyMuPDF (``fitz``) or ``pypdf``."""
    backends: list[str]
    if prefer_backend == "pypdf":
        backends = ["pypdf", "fitz"]
    elif prefer_backend == "fitz":
        backends = ["fitz", "pypdf"]
    elif prefer_backend == "none":
        backends = []
    else:
        backends = ["fitz", "pypdf"]

    for backend in backends:
        if backend == "fitz":
            try:
                import fitz  # type: ignore[import-untyped]
            except ImportError:
                continue
            try:
                doc = fitz.open(stream=data, filetype="pdf")
            except Exception as exc:
                return {"ok": False, "error": "pdf_parse_error", "detail": str(exc)[:300]}
            try:
                total = len(doc)
                indices = _parse_page_selection(pages, total)
                sections: list[str] = []
                extracted_pages: list[int] = []
                for idx in indices:
                    page = doc[idx]
                    extracted_pages.append(idx + 1)
                    page_text = (page.get_text("text") or "").strip()
                    table_blocks: list[str] = []
                    if hasattr(page, "find_tables"):
                        try:
                            found = page.find_tables()
                            for tbl in getattr(found, "tables", ()) or ():
                                rows = tbl.extract() or []
                                lines = [
                                    " | ".join(str(cell or "").strip().replace("\n", " ") for cell in row)
                                    for row in rows
                                    if any(str(cell or "").strip() for cell in row)
                                ]
                                if lines:
                                    table_blocks.append("\n".join(lines))
                        except Exception:
                            pass
                    body = page_text
                    if table_blocks:
                        joined_tables = "\n\n".join(table_blocks)
                        if joined_tables not in body:
                            body = f"{body}\n\n[Tables]\n{joined_tables}".strip()
                    sections.append(f"--- Page {idx + 1} ---\n{body}".strip())
                full_text = "\n\n".join(sections)
                truncated = len(full_text) > max_chars
                return {
                    "ok": True,
                    "backend": "fitz",
                    "total_pages": total,
                    "pages_extracted": extracted_pages,
                    "text": full_text[:max_chars],
                    "truncated": truncated,
                    "content_length": len(full_text),
                }
            finally:
                doc.close()

        if backend == "pypdf":
            try:
                import pypdf  # type: ignore[import-untyped]
            except ImportError:
                continue
            try:
                reader = pypdf.PdfReader(io.BytesIO(data))
                total = len(reader.pages)
                indices = _parse_page_selection(pages, total)
                sections = []
                extracted_pages = []
                for idx in indices:
                    extracted_pages.append(idx + 1)
                    page_text = (reader.pages[idx].extract_text() or "").strip()
                    sections.append(f"--- Page {idx + 1} ---\n{page_text}".strip())
                full_text = "\n\n".join(sections)
                truncated = len(full_text) > max_chars
                return {
                    "ok": True,
                    "backend": "pypdf",
                    "total_pages": total,
                    "pages_extracted": extracted_pages,
                    "text": full_text[:max_chars],
                    "truncated": truncated,
                    "content_length": len(full_text),
                }
            except ValueError as exc:
                return {"ok": False, "error": "invalid_pages", "detail": str(exc)[:300]}
            except Exception as exc:
                return {"ok": False, "error": "pdf_parse_error", "detail": str(exc)[:300]}

    return {
        "ok": False,
        "error": "pdf_backend_unavailable",
        "detail": "Neither pypdf nor PyMuPDF (fitz) is installed; install pypdf or pymupdf to extract PDFs.",
    }


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_stdlib_png(width: int, height: int, color_type: int, bpp: int, pixels: bytes) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    stride = width * bpp
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        raw_rows.extend(pixels[y * stride:(y + 1) * stride])
    compressed = zlib.compress(bytes(raw_rows), level=6)
    return _PNG_SIGNATURE + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")


def _decode_stdlib_png(data: bytes) -> tuple[int, int, int, int, bytes] | None:
    """Decode an uncompressed/filtered non-interlaced 8-bit PNG (L/RGB/RGBA) without PIL."""
    if not data.startswith(_PNG_SIGNATURE):
        return None
    pos = len(_PNG_SIGNATURE)
    width = height = bit_depth = color_type = interlace = 0
    idat_parts: list[bytes] = []
    ihdr_seen = False
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        pos += 8
        if pos + length + 4 > len(data):
            return None
        chunk_data = data[pos:pos + length]
        pos += length + 4
        if ctype == b"IHDR":
            if length != 13:
                return None
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", chunk_data)
            if bit_depth != 8 or comp != 0 or filt != 0 or interlace != 0:
                return None
            ihdr_seen = True
        elif ctype == b"IDAT":
            idat_parts.append(chunk_data)
        elif ctype == b"IEND":
            break
    if not ihdr_seen or width <= 0 or height <= 0:
        return None
    bpp_map = {0: 1, 2: 3, 6: 4}
    if color_type not in bpp_map:
        return None
    bpp = bpp_map[color_type]
    stride = width * bpp
    try:
        raw = zlib.decompress(b"".join(idat_parts))
    except zlib.error:
        return None
    if len(raw) != height * (stride + 1):
        return None
    out = bytearray(height * stride)
    prev = bytearray(stride)
    for y in range(height):
        row_start = y * (stride + 1)
        ftype = raw[row_start]
        src = raw[row_start + 1:row_start + 1 + stride]
        cur = bytearray(stride)
        if ftype == 0:
            cur[:] = src
        elif ftype == 1:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (src[i] + left) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                cur[i] = (src[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (src[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                cur[i] = (src[i] + pr) & 0xFF
        else:
            return None
        out[y * stride:(y + 1) * stride] = cur
        prev = cur
    return width, height, color_type, bpp, bytes(out)


def _crop_and_resize_stdlib_png(
    raw_bytes: bytes,
    coords: list[float],
    clamped_scale: float,
    max_image_dim: int,
    max_image_bytes: int,
    rel_path: str,
) -> dict[str, Any]:
    decoded = _decode_stdlib_png(raw_bytes)
    if decoded is None:
        return {"ok": False, "error": "pil_unavailable", "detail": "Pillow (PIL) is required for this image format."}
    orig_w, orig_h, color_type, bpp, pixels = decoded
    x1, y1, x2, y2 = coords
    is_normalized = 0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0 and (orig_w > 1 or orig_h > 1)
    if is_normalized:
        px1, py1, px2, py2 = int(round(x1 * orig_w)), int(round(y1 * orig_h)), int(round(x2 * orig_w)), int(round(y2 * orig_h))
    else:
        px1, py1, px2, py2 = int(round(x1)), int(round(y1)), int(round(x2)), int(round(y2))
    px1 = max(0, min(orig_w, px1))
    py1 = max(0, min(orig_h, py1))
    px2 = max(0, min(orig_w, px2))
    py2 = max(0, min(orig_h, py2))
    if px2 <= px1 or py2 <= py1:
        return {"ok": False, "error": "invalid_bbox", "detail": "empty or inverted crop box"}

    crop_w = px2 - px1
    crop_h = py2 - py1
    orig_stride = orig_w * bpp
    crop_buf = bytearray(crop_w * crop_h * bpp)
    crop_stride = crop_w * bpp
    for y in range(crop_h):
        src_off = (py1 + y) * orig_stride + px1 * bpp
        crop_buf[y * crop_stride:(y + 1) * crop_stride] = pixels[src_off:src_off + crop_stride]

    target_w = max(1, int(round(crop_w * clamped_scale)))
    target_h = max(1, int(round(crop_h * clamped_scale)))
    if max(target_w, target_h) > max_image_dim:
        ratio = max_image_dim / float(max(target_w, target_h))
        target_w = max(1, int(round(target_w * ratio)))
        target_h = max(1, int(round(target_h * ratio)))

    def _resize_nn(tw: int, th: int) -> bytes:
        out_buf = bytearray(tw * th * bpp)
        out_stride = tw * bpp
        for oy in range(th):
            sy = min(crop_h - 1, int(oy * crop_h / th))
            src_row = sy * crop_stride
            dst_row = oy * out_stride
            for ox in range(tw):
                sx = min(crop_w - 1, int(ox * crop_w / tw))
                s = src_row + sx * bpp
                d = dst_row + ox * bpp
                out_buf[d:d + bpp] = crop_buf[s:s + bpp]
        return bytes(out_buf)

    out_w, out_h = target_w, target_h
    png_bytes = _encode_stdlib_png(out_w, out_h, color_type, bpp, _resize_nn(out_w, out_h))
    while len(png_bytes) > max_image_bytes and min(out_w, out_h) > 32:
        out_w = max(1, int(out_w * 0.75))
        out_h = max(1, int(out_h * 0.75))
        png_bytes = _encode_stdlib_png(out_w, out_h, color_type, bpp, _resize_nn(out_w, out_h))

    if len(png_bytes) > max_image_bytes:
        return {"ok": False, "error": "image_too_large", "detail": f"encoded PNG exceeds {max_image_bytes} bytes"}

    b64 = base64.b64encode(png_bytes).decode("ascii")
    return {
        "ok": True,
        "image_path": rel_path,
        "original_size": [orig_w, orig_h],
        "crop_bbox_px": [px1, py1, px2, py2],
        "output_size": [out_w, out_h],
        "scale_applied": round(out_w / float(crop_w), 4),
        "mime_type": "image/png",
        "byte_length": len(png_bytes),
        "image_sha256": hashlib.sha256(png_bytes).hexdigest(),
        "data_uri": f"data:image/png;base64,{b64}",
    }


def tool_definitions() -> list[dict[str, Any]]:
    """Return canonical tool definitions compatible with ``APIModelAdapter.chat(..., tools=...)``."""
    return [
        {
            "name": "web_search",
            "description": (
                "Search the open web for factual sources and citations. "
                "Blocked task references are automatically excluded from results."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query string.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": f"Maximum number of results to return (1-{MAX_SEARCH_RESULTS_CAP}, default {DEFAULT_MAX_SEARCH_RESULTS}).",
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "web_fetch",
            "description": (
                "Fetch an HTTP(S) web page and return extracted plain text. "
                "Private/internal URLs, HTTPS downgrades, and blocked task references are denied."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Public http:// or https:// URL to fetch.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": f"Maximum characters of extracted text to return (default {DEFAULT_MAX_FETCH_CHARS}).",
                    },
                },
                "required": ["url"],
            },
        },
        {
            "name": "pdf_extract",
            "description": (
                "Extract text and tables from a local PDF within the task workspace or an allowed HTTP(S) PDF URL."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "Workspace-relative local PDF path or allowed http(s):// PDF URL.",
                    },
                    "pages": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Optional 1-based page numbers to extract (e.g. [1, 2]). Omit to extract all pages.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": f"Maximum characters of extracted text to return (default {DEFAULT_MAX_PDF_CHARS}).",
                    },
                },
                "required": ["source"],
            },
        },
        {
            "name": "crop_and_zoom",
            "description": (
                "Crop a region of interest from a workspace image and upscale it for fine-grained visual inspection "
                "(e.g. small plaques, charts, or dense tables). Returns a bounded PNG data URI."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "image_path": {
                        "type": "string",
                        "description": "Workspace-relative local image path.",
                    },
                    "bbox": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "Bounding box [x1, y1, x2, y2] in normalized 0..1 coordinates or pixel coordinates.",
                    },
                    "scale": {
                        "type": "number",
                        "description": f"Upscale factor ({MIN_CROP_SCALE}..{MAX_CROP_SCALE}, default {DEFAULT_CROP_SCALE}).",
                    },
                },
                "required": ["image_path", "bbox"],
            },
        },
    ]


class WebToolSession:
    """Stateful, offline-safe session for executing the 4 DynBench retrieval tools with audit logging."""

    def __init__(
        self,
        *,
        allow_network: bool | None = None,
        workspace_root: Path | str | None = None,
        blocked_urls: Iterable[str] = (),
        blocked_domains: Iterable[str] = (),
        blocked_titles: Iterable[str] = (),
        blocked_references: Any = None,
        search_backend: Callable[..., Any] | None = None,
        dns_resolver: Callable[[str, int], Iterable[str]] | None = None,
        opener_factory: Callable[[NoDowngradeRedirect], urllib.request.OpenerDirector] | None = None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        max_fetch_bytes: int = DEFAULT_MAX_FETCH_BYTES,
        max_pdf_bytes: int = DEFAULT_MAX_PDF_BYTES,
        max_image_dim: int = DEFAULT_MAX_IMAGE_DIM,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        pdf_backend: str | None = None,
    ) -> None:
        if allow_network is None:
            self.allow_network = os.environ.get(ENV_ALLOW_LIVE_WEB) == "1"
        else:
            self.allow_network = bool(allow_network)

        self.workspace_root: Path | None = Path(workspace_root).resolve() if workspace_root is not None else None
        self.blocked_policy = BlockedReferencePolicy.from_spec(
            blocked_references,
            blocked_urls=blocked_urls,
            blocked_domains=blocked_domains,
            blocked_titles=blocked_titles,
        )
        self._search_backend = search_backend
        self._dns_resolver = dns_resolver
        self._opener_factory = opener_factory
        self.timeout_sec = float(timeout_sec)
        self.max_fetch_bytes = int(max_fetch_bytes)
        self.max_pdf_bytes = int(max_pdf_bytes)
        self.max_image_dim = max(64, int(max_image_dim))
        self.max_image_bytes = max(4096, int(max_image_bytes))
        self.max_redirects = max(0, int(max_redirects))
        self._pdf_backend = pdf_backend

        self._audit_events: list[dict[str, Any]] = []
        self._blocked_hits: int = 0
        self._ssrf_blocks: int = 0

    def tool_definitions(self) -> list[dict[str, Any]]:
        return tool_definitions()

    def audit_summary(self) -> dict[str, Any]:
        """Return a pointer-only audit summary (counts, hashes, redacted targets; no raw secrets or bodies)."""
        return {
            "allow_network": self.allow_network,
            "tool_calls_count": len(self._audit_events),
            "blocked_hits": self._blocked_hits,
            "ssrf_blocks": self._ssrf_blocks,
            "events": list(self._audit_events),
        }

    def _record_audit(
        self,
        *,
        tool: str,
        args_sha256: str,
        ok: bool,
        started: float,
        error: str | None = None,
        target: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "tool": tool,
            "ok": ok,
            "args_sha256": args_sha256,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 2),
        }
        if error:
            entry["error"] = error
        if target:
            entry["target"] = target
        if extra:
            entry.update(extra)
        self._audit_events.append(entry)

    def _build_opener(self, *, check_blocked: bool = True) -> urllib.request.OpenerDirector:
        handler = NoDowngradeRedirect(
            url_validator=lambda u: validate_url(u, resolve_dns=True, dns_resolver=self._dns_resolver),
            blocked_policy=self.blocked_policy if check_blocked else None,
            max_redirects=self.max_redirects,
        )
        if self._opener_factory is not None:
            return self._opener_factory(handler)
        return urllib.request.build_opener(handler)

    def _resolve_local_path(self, raw_path: str) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("path must be a non-empty string")
        if "\x00" in raw_path:
            raise PathTraversalError("path contains null byte")
        if self.workspace_root is None:
            raise PermissionError("workspace_not_configured")
        root = self.workspace_root
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise PathTraversalError(f"cannot resolve path: {exc}") from exc
        if resolved == root or not resolved.is_relative_to(root):
            raise PathTraversalError("path escapes configured workspace root")
        return resolved

    def _http_fetch_bytes(
        self,
        url: str,
        *,
        max_bytes: int,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        check_blocked: bool = True,
    ) -> dict[str, Any]:
        # Step 1: Static SSRF validation (scheme, host, literal IP) without touching DNS/network.
        try:
            validated_url = validate_url(url, resolve_dns=False)
        except SSRFBlockedError as exc:
            self._ssrf_blocks += 1
            return {"ok": False, "error": "ssrf_blocked", "detail": str(exc)}

        # Step 2: Blocked-reference enforcement before any network activity.
        if check_blocked:
            blocked_reason = self.blocked_policy.check_url(validated_url)
            if blocked_reason is not None:
                self._blocked_hits += 1
                return {"ok": False, "error": "blocked_reference", "detail": blocked_reason}

        # Step 3: Offline-safe gate.
        if not self.allow_network:
            return {"ok": False, "error": "network_disabled"}

        # Step 4: DNS-level SSRF validation.
        try:
            validate_url(validated_url, resolve_dns=True, dns_resolver=self._dns_resolver)
        except SSRFBlockedError as exc:
            self._ssrf_blocks += 1
            return {"ok": False, "error": "ssrf_blocked", "detail": str(exc)}

        req_headers = {"User-Agent": "dynbench-web-tools/1"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(validated_url, data=data, method=method, headers=req_headers)
        safe_url = redact_url_secrets(validated_url)
        opener = self._build_opener(check_blocked=check_blocked)
        try:
            with opener.open(req, timeout=self.timeout_sec) as resp:
                final_url = resp.geturl() or validated_url
                validate_url(final_url, resolve_dns=True, dns_resolver=self._dns_resolver)
                if check_blocked:
                    final_blocked = self.blocked_policy.check_url(final_url)
                    if final_blocked is not None:
                        self._blocked_hits += 1
                        return {"ok": False, "error": "blocked_reference", "detail": final_blocked}
                raw_body = resp.read(max_bytes + 1)
                truncated_bytes = len(raw_body) > max_bytes
                body = raw_body[:max_bytes]
                status = int(getattr(resp, "status", 200) or 200)
                content_type = str(resp.headers.get("Content-Type") or "") if resp.headers else ""
                return {
                    "ok": True,
                    "url": safe_url,
                    "final_url": redact_url_secrets(final_url),
                    "status": status,
                    "content_type": content_type,
                    "body": body,
                    "truncated_bytes": truncated_bytes,
                }
        except BlockedReferenceError as exc:
            self._blocked_hits += 1
            return {"ok": False, "error": "blocked_reference", "detail": str(exc)}
        except RedirectDowngradeError as exc:
            self._ssrf_blocks += 1
            return {"ok": False, "error": "redirect_downgrade", "detail": str(exc)}
        except SSRFBlockedError as exc:
            self._ssrf_blocks += 1
            return {"ok": False, "error": "ssrf_blocked", "detail": str(exc)}
        except WebToolSecurityError as exc:
            return {"ok": False, "error": exc.error_code, "detail": str(exc)}
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and getattr(exc, "fp", None) is not None:
                exc.close()
            msg = str(exc).replace(validated_url, safe_url)
            return {"ok": False, "error": "fetch_failed", "detail": msg[:300]}

    def _run_env_search(self, query: str, max_results: int) -> dict[str, Any]:
        """Run a live search via an env-configured search provider (Tavily, Serper, Brave, or custom JSON)."""
        custom_url = os.environ.get("DYNBENCH_SEARCH_URL", "").strip()
        if custom_url:
            sep = "&" if "?" in custom_url else "?"
            endpoint = f"{custom_url}{sep}{urllib.parse.urlencode({'q': query, 'max_results': max_results})}"
            headers = {}
            api_key = os.environ.get("DYNBENCH_SEARCH_API_KEY", "").strip()
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            fetched = self._http_fetch_bytes(
                endpoint, max_bytes=self.max_fetch_bytes, headers=headers, check_blocked=False,
            )
            if not fetched.get("ok"):
                return fetched
            try:
                payload = json.loads(fetched["body"].decode("utf-8", "replace"))
            except ValueError:
                return {"ok": False, "error": "search_parse_error"}
            items = payload.get("results", payload) if isinstance(payload, dict) else payload
            return {"ok": True, "provider": "custom", "raw_results": items if isinstance(items, list) else []}

        tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
        if tavily_key:
            body = json.dumps({
                "api_key": tavily_key,
                "query": query,
                "max_results": max_results,
            }).encode("utf-8")
            fetched = self._http_fetch_bytes(
                "https://api.tavily.com/search",
                max_bytes=self.max_fetch_bytes,
                method="POST",
                headers={"Content-Type": "application/json"},
                data=body,
                check_blocked=False,
            )
            if not fetched.get("ok"):
                return fetched
            try:
                payload = json.loads(fetched["body"].decode("utf-8", "replace"))
            except ValueError:
                return {"ok": False, "error": "search_parse_error"}
            return {"ok": True, "provider": "tavily", "raw_results": payload.get("results") or []}

        serper_key = os.environ.get("SERPER_API_KEY", "").strip()
        if serper_key:
            body = json.dumps({"q": query, "num": max_results}).encode("utf-8")
            fetched = self._http_fetch_bytes(
                "https://google.serper.dev/search",
                max_bytes=self.max_fetch_bytes,
                method="POST",
                headers={"Content-Type": "application/json", "X-API-KEY": serper_key},
                data=body,
                check_blocked=False,
            )
            if not fetched.get("ok"):
                return fetched
            try:
                payload = json.loads(fetched["body"].decode("utf-8", "replace"))
            except ValueError:
                return {"ok": False, "error": "search_parse_error"}
            organic = payload.get("organic") or []
            norm = [
                {"title": r.get("title", ""), "url": r.get("link", ""), "snippet": r.get("snippet", "")}
                for r in organic
                if isinstance(r, dict)
            ]
            return {"ok": True, "provider": "serper", "raw_results": norm}

        brave_key = os.environ.get("BRAVE_API_KEY", "").strip()
        if brave_key:
            endpoint = f"https://api.search.brave.com/res/v1/web/search?{urllib.parse.urlencode({'q': query, 'count': max_results})}"
            fetched = self._http_fetch_bytes(
                endpoint,
                max_bytes=self.max_fetch_bytes,
                headers={"Accept": "application/json", "X-Subscription-Token": brave_key},
                check_blocked=False,
            )
            if not fetched.get("ok"):
                return fetched
            try:
                payload = json.loads(fetched["body"].decode("utf-8", "replace"))
            except ValueError:
                return {"ok": False, "error": "search_parse_error"}
            web_results = (payload.get("web") or {}).get("results") or []
            norm = [
                {"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("description", "")}
                for r in web_results
                if isinstance(r, dict)
            ]
            return {"ok": True, "provider": "brave", "raw_results": norm}

        return {"ok": False, "error": "search_backend_not_configured"}

    def web_search(self, query: str, max_results: int = DEFAULT_MAX_SEARCH_RESULTS) -> dict[str, Any]:
        """Search via injected callable or configured search provider, filtering ``blocked_references``."""
        if not isinstance(query, str) or not query.strip():
            return {"ok": False, "error": "invalid_query", "detail": "query must be a non-empty string"}
        q = query.strip()
        try:
            limit = max(1, min(MAX_SEARCH_RESULTS_CAP, int(max_results)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_max_results"}

        if self._search_backend is not None:
            try:
                raw = self._search_backend(q, limit)
            except Exception as exc:
                return {"ok": False, "error": "search_backend_error", "detail": str(exc)[:300]}
            raw_results = raw.get("results", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            provider = "callable"
        else:
            if not self.allow_network:
                return {"ok": False, "error": "network_disabled"}
            res = self._run_env_search(q, limit)
            if not res.get("ok"):
                return res
            raw_results = res.get("raw_results") or []
            provider = str(res.get("provider") or "env")

        kept, blocked_count = self.blocked_policy.filter_search_results(raw_results)
        self._blocked_hits += blocked_count

        bounded: list[dict[str, str]] = []
        for item in kept[:limit]:
            title = str(item.get("title") or "").strip()[:300]
            url = redact_url_secrets(str(item.get("url") or "").strip())[:1000]
            snippet = str(item.get("snippet") or item.get("content") or "").strip()[:1000]
            bounded.append({"title": title, "url": url, "snippet": snippet})

        return {
            "ok": True,
            "provider": provider,
            "query": q,
            "results": bounded,
            "result_count": len(bounded),
            "filtered_count": blocked_count,
        }

    def web_fetch(self, url: str, max_chars: int = DEFAULT_MAX_FETCH_CHARS) -> dict[str, Any]:
        """Fetch an allowed public HTTP(S) URL and return bounded extracted text."""
        if not isinstance(url, str) or not url.strip():
            return {"ok": False, "error": "invalid_url", "detail": "url must be a non-empty string"}
        try:
            char_limit = max(100, min(MAX_FETCH_CHARS_CAP, int(max_chars)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_max_chars"}

        fetched = self._http_fetch_bytes(url, max_bytes=self.max_fetch_bytes, check_blocked=True)
        if not fetched.get("ok"):
            return fetched

        raw_text = fetched["body"].decode("utf-8", "replace")
        ct = str(fetched.get("content_type") or "").lower()
        is_html = "html" in ct or raw_text.lstrip()[:256].lower().startswith(("<!doctype html", "<html"))
        extracted = html_to_text(raw_text) if is_html else raw_text.strip()
        truncated = len(extracted) > char_limit or bool(fetched.get("truncated_bytes"))
        return {
            "ok": True,
            "url": fetched["url"],
            "final_url": fetched["final_url"],
            "status": fetched["status"],
            "content_type": fetched["content_type"],
            "text": extracted[:char_limit],
            "truncated": truncated,
            "content_length": len(extracted),
            "body_sha256": hashlib.sha256(fetched["body"]).hexdigest(),
        }

    def pdf_extract(
        self,
        source: str,
        pages: list[int] | str | None = None,
        max_chars: int = DEFAULT_MAX_PDF_CHARS,
    ) -> dict[str, Any]:
        """Extract text/tables from a workspace-confined local PDF or an allowed HTTP(S) PDF URL."""
        if not isinstance(source, str) or not source.strip():
            return {"ok": False, "error": "invalid_source", "detail": "source must be a non-empty path or URL"}
        try:
            char_limit = max(100, min(MAX_PDF_CHARS_CAP, int(max_chars)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid_max_chars"}

        src = source.strip()
        is_url = bool(_SCHEME_PREFIX_RE.match(src))
        if is_url:
            fetched = self._http_fetch_bytes(src, max_bytes=self.max_pdf_bytes, check_blocked=True)
            if not fetched.get("ok"):
                return fetched
            pdf_bytes = fetched["body"]
            source_label = fetched["final_url"]
        else:
            try:
                resolved = self._resolve_local_path(src)
            except PathTraversalError as exc:
                return {"ok": False, "error": "path_traversal_blocked", "detail": str(exc)}
            except PermissionError:
                return {"ok": False, "error": "workspace_not_configured"}
            except ValueError as exc:
                return {"ok": False, "error": "invalid_source", "detail": str(exc)}
            if not resolved.is_file():
                return {"ok": False, "error": "file_not_found"}
            try:
                size = resolved.stat().st_size
                if size > self.max_pdf_bytes:
                    return {"ok": False, "error": "file_too_large", "detail": f"exceeds {self.max_pdf_bytes} bytes"}
                pdf_bytes = resolved.read_bytes()
            except OSError as exc:
                return {"ok": False, "error": "read_error", "detail": str(exc)[:300]}
            source_label = str(resolved.relative_to(self.workspace_root))  # type: ignore[arg-type]

        result = _extract_pdf_bytes(
            pdf_bytes,
            pages=pages,
            max_chars=char_limit,
            prefer_backend=self._pdf_backend,
        )
        if result.get("ok"):
            result["source"] = source_label
            result["pdf_sha256"] = hashlib.sha256(pdf_bytes).hexdigest()
        return result

    def crop_and_zoom(
        self,
        image_path: str,
        bbox: list[float] | tuple[float, ...],
        scale: float = DEFAULT_CROP_SCALE,
    ) -> dict[str, Any]:
        """Deterministically crop a workspace image and upscale it, returning a bounded base64 PNG data URI."""
        try:
            resolved = self._resolve_local_path(image_path)
        except PathTraversalError as exc:
            return {"ok": False, "error": "path_traversal_blocked", "detail": str(exc)}
        except PermissionError:
            return {"ok": False, "error": "workspace_not_configured"}
        except ValueError as exc:
            return {"ok": False, "error": "invalid_image_path", "detail": str(exc)}

        if not resolved.is_file():
            return {"ok": False, "error": "file_not_found"}

        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            return {"ok": False, "error": "invalid_bbox", "detail": "bbox must be a 4-element list [x1, y1, x2, y2]"}
        try:
            coords = [float(v) for v in bbox]
            if any(isinstance(v, bool) for v in bbox):
                raise ValueError("bbox values must be numeric")
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": "invalid_bbox", "detail": str(exc)}

        try:
            if isinstance(scale, bool):
                raise ValueError("scale must be numeric")
            req_scale = float(scale)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": "invalid_scale", "detail": str(exc)}
        clamped_scale = max(MIN_CROP_SCALE, min(MAX_CROP_SCALE, req_scale))

        rel_path = str(resolved.relative_to(self.workspace_root))  # type: ignore[arg-type]
        try:
            from PIL import Image
        except ImportError:
            try:
                raw_bytes = resolved.read_bytes()
            except OSError as exc:
                return {"ok": False, "error": "image_open_error", "detail": str(exc)[:300]}
            return _crop_and_resize_stdlib_png(
                raw_bytes, coords, clamped_scale, self.max_image_dim, self.max_image_bytes, rel_path,
            )

        try:
            with Image.open(resolved) as img:
                img.load()
                orig_w, orig_h = img.size
                if orig_w <= 0 or orig_h <= 0:
                    return {"ok": False, "error": "invalid_image"}

                x1, y1, x2, y2 = coords
                is_normalized = (
                    0.0 <= x1 < x2 <= 1.0
                    and 0.0 <= y1 < y2 <= 1.0
                    and (orig_w > 1 or orig_h > 1)
                )
                if is_normalized:
                    px1 = int(round(x1 * orig_w))
                    py1 = int(round(y1 * orig_h))
                    px2 = int(round(x2 * orig_w))
                    py2 = int(round(y2 * orig_h))
                else:
                    px1 = int(round(x1))
                    py1 = int(round(y1))
                    px2 = int(round(x2))
                    py2 = int(round(y2))

                px1 = max(0, min(orig_w, px1))
                py1 = max(0, min(orig_h, py1))
                px2 = max(0, min(orig_w, px2))
                py2 = max(0, min(orig_h, py2))
                if px2 <= px1 or py2 <= py1:
                    return {"ok": False, "error": "invalid_bbox", "detail": "empty or inverted crop box"}

                crop = img.crop((px1, py1, px2, py2))
                crop_w, crop_h = crop.size
                target_w = max(1, int(round(crop_w * clamped_scale)))
                target_h = max(1, int(round(crop_h * clamped_scale)))

                if max(target_w, target_h) > self.max_image_dim:
                    ratio = self.max_image_dim / float(max(target_w, target_h))
                    target_w = max(1, int(round(target_w * ratio)))
                    target_h = max(1, int(round(target_h * ratio)))

                resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
                out_img = crop.resize((target_w, target_h), resample=resample)

                def _encode_png(im) -> bytes:
                    buf = io.BytesIO()
                    im.save(buf, format="PNG", compress_level=6, optimize=False)
                    return buf.getvalue()

                png_bytes = _encode_png(out_img)
                while len(png_bytes) > self.max_image_bytes and min(out_img.size) > 32:
                    nw = max(1, int(out_img.size[0] * 0.75))
                    nh = max(1, int(out_img.size[1] * 0.75))
                    out_img = out_img.resize((nw, nh), resample=resample)
                    png_bytes = _encode_png(out_img)

                if len(png_bytes) > self.max_image_bytes:
                    return {
                        "ok": False,
                        "error": "image_too_large",
                        "detail": f"encoded PNG exceeds {self.max_image_bytes} bytes",
                    }

                b64 = base64.b64encode(png_bytes).decode("ascii")
                out_w, out_h = out_img.size
                return {
                    "ok": True,
                    "image_path": str(resolved.relative_to(self.workspace_root)),  # type: ignore[arg-type]
                    "original_size": [orig_w, orig_h],
                    "crop_bbox_px": [px1, py1, px2, py2],
                    "output_size": [out_w, out_h],
                    "scale_applied": round(out_w / float(crop_w), 4),
                    "mime_type": "image/png",
                    "byte_length": len(png_bytes),
                    "image_sha256": hashlib.sha256(png_bytes).hexdigest(),
                    "data_uri": f"data:image/png;base64,{b64}",
                }
        except OSError as exc:
            return {"ok": False, "error": "image_open_error", "detail": str(exc)[:300]}

    def dispatch(self, name: str, arguments: dict[str, Any] | str | None = None) -> dict[str, Any]:
        """Execute a tool call by name and record a pointer-only audit event."""
        started = time.monotonic()
        if arguments is None:
            parsed_args: dict[str, Any] = {}
        elif isinstance(arguments, str):
            try:
                loaded = json.loads(arguments)
            except ValueError:
                out = {"ok": False, "error": "invalid_arguments", "detail": "arguments string is not valid JSON"}
                self._record_audit(tool=str(name), args_sha256=_sha256_text(arguments), ok=False, started=started, error=out["error"])
                return out
            if not isinstance(loaded, dict):
                out = {"ok": False, "error": "invalid_arguments", "detail": "arguments must be a JSON object"}
                self._record_audit(tool=str(name), args_sha256=_sha256_text(arguments), ok=False, started=started, error=out["error"])
                return out
            parsed_args = loaded
        elif isinstance(arguments, dict):
            parsed_args = dict(arguments)
        else:
            out = {"ok": False, "error": "invalid_arguments", "detail": "arguments must be a dict or JSON string"}
            self._record_audit(tool=str(name), args_sha256=_sha256_text(repr(arguments)), ok=False, started=started, error=out["error"])
            return out

        args_sha = _sha256_text(json.dumps(parsed_args, sort_keys=True, ensure_ascii=False, default=str))
        target: str | None = None
        extra: dict[str, Any] = {}

        if name == "web_search":
            query = parsed_args.get("query", "")
            max_results = parsed_args.get("max_results", DEFAULT_MAX_SEARCH_RESULTS)
            out = self.web_search(query, max_results=max_results)
            if out.get("ok"):
                extra["result_count"] = out.get("result_count", 0)
                extra["filtered_count"] = out.get("filtered_count", 0)
        elif name == "web_fetch":
            url = parsed_args.get("url", "")
            max_chars = parsed_args.get("max_chars", DEFAULT_MAX_FETCH_CHARS)
            target = redact_url_secrets(url) if isinstance(url, str) else None
            out = self.web_fetch(url, max_chars=max_chars)
            if out.get("ok"):
                extra["status"] = out.get("status")
                extra["body_sha256"] = out.get("body_sha256")
        elif name == "pdf_extract":
            source = parsed_args.get("source", "")
            pages = parsed_args.get("pages")
            max_chars = parsed_args.get("max_chars", DEFAULT_MAX_PDF_CHARS)
            if isinstance(source, str):
                target = redact_url_secrets(source) if _SCHEME_PREFIX_RE.match(source.strip()) else source.strip()
            out = self.pdf_extract(source, pages=pages, max_chars=max_chars)
            if out.get("ok"):
                extra["total_pages"] = out.get("total_pages")
                extra["pdf_sha256"] = out.get("pdf_sha256")
        elif name == "crop_and_zoom":
            image_path = parsed_args.get("image_path", "")
            bbox = parsed_args.get("bbox")
            scale = parsed_args.get("scale", DEFAULT_CROP_SCALE)
            target = image_path.strip() if isinstance(image_path, str) else None
            out = self.crop_and_zoom(image_path, bbox=bbox, scale=scale)  # type: ignore[arg-type]
            if out.get("ok"):
                extra["output_size"] = out.get("output_size")
                extra["image_sha256"] = out.get("image_sha256")
        else:
            out = {"ok": False, "error": f"unknown_tool: {name}"}

        self._record_audit(
            tool=str(name),
            args_sha256=args_sha,
            ok=bool(out.get("ok")),
            started=started,
            error=None if out.get("ok") else str(out.get("error") or "error"),
            target=target,
            extra=extra or None,
        )
        return out

    def request(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Optional ToolHost-compatible JSON-RPC bridge (``tools`` / ``call`` / ``state``)."""
        op = msg.get("op")
        if op == "tools":
            return {"tools": self.tool_definitions()}
        if op == "call":
            return self.dispatch(str(msg.get("name") or ""), msg.get("arguments"))
        if op == "state":
            return {"state": self.audit_summary()}
        return {"ok": False, "error": f"unknown_op: {op}"}

    def close(self) -> None:
        """No-op lifecycle hook for ToolHost compatibility."""


__all__ = [
    "ENV_ALLOW_LIVE_WEB",
    "DEFAULT_MAX_SEARCH_RESULTS",
    "DEFAULT_MAX_FETCH_CHARS",
    "DEFAULT_MAX_PDF_CHARS",
    "DEFAULT_CROP_SCALE",
    "WebToolSecurityError",
    "SSRFBlockedError",
    "RedirectDowngradeError",
    "BlockedReferenceError",
    "PathTraversalError",
    "BlockedReferencePolicy",
    "NoDowngradeRedirect",
    "WebToolSession",
    "html_to_text",
    "is_blocked_ip",
    "redact_url_secrets",
    "tool_definitions",
    "validate_url",
]
