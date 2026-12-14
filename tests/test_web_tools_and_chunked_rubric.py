"""Offline unit tests for Workstream 2:
- Reusable P0 Open-Web & Visual Retrieval Tool Primitive (``dynbench.platforms.web_tools``)
- Automatic Chunked Rubric Evaluation & continuous score preservation (``dynbench.compose.judges``)
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import sys
import threading
import time
import types
import urllib.request
from pathlib import Path

import pytest

from dynbench.adapters.models.api import wire_tools
from dynbench.benchmarks.base import ModelHandle, RunContext
from dynbench.compose.judges import DEFAULT_RUBRIC_CHUNK_SIZE, rubric_judge
from dynbench.core.models import ModelResponse
from dynbench.platforms.web_tools import (
    ENV_ALLOW_LIVE_WEB,
    BlockedReferenceError,
    BlockedReferencePolicy,
    NoDowngradeRedirect,
    RedirectDowngradeError,
    SSRFBlockedError,
    WebToolSession,
    _decode_stdlib_png,
    _encode_stdlib_png,
    html_to_text,
    is_blocked_ip,
    redact_url_secrets,
    tool_definitions,
    validate_url,
)


# ---------------------------------------------------------------------------
# Helpers for fake HTTP responses & synthetic test files
# ---------------------------------------------------------------------------


class _FakeHTTPResponse:
    def __init__(self, url: str, body: bytes, *, status: int = 200, content_type: str = "text/html; charset=utf-8"):
        self._url = url
        self._stream = io.BytesIO(body)
        self.status = status
        self.headers = {"Content-Type": content_type}

    def geturl(self) -> str:
        return self._url

    def read(self, n: int = -1) -> bytes:
        return self._stream.read(n)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _ScriptedOpener:
    """Offline urllib opener that replays HTTP responses and invokes ``NoDowngradeRedirect``."""

    def __init__(self, handler: NoDowngradeRedirect, routes: dict[str, dict]):
        self.handler = handler
        self.routes = routes
        self.seen_requests: list[urllib.request.Request] = []

    def open(self, req: urllib.request.Request, timeout: float = 15.0):
        cur = req
        while True:
            self.seen_requests.append(cur)
            entry = self.routes[cur.full_url]
            status = int(entry.get("status", 200))
            if status in (301, 302, 303, 307, 308):
                newurl = entry["location"]
                next_req = self.handler.redirect_request(
                    cur, io.BytesIO(b""), status, "Redirect", {"Location": newurl}, newurl,
                )
                assert next_req is not None
                cur = next_req
                continue
            return _FakeHTTPResponse(
                cur.full_url,
                entry.get("body", b""),
                status=status,
                content_type=entry.get("content_type", "text/html; charset=utf-8"),
            )


def _make_synthetic_quadrant_png(path: Path, width: int = 200, height: int = 100) -> Path:
    """Create a 4-quadrant 8-bit RGB PNG without optional deps: TL=red, TR=green, BL=blue, BR=yellow."""
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            off = (y * width + x) * 3
            if y < height // 2 and x < width // 2:
                buf[off:off + 3] = bytes((255, 0, 0))
            elif y < height // 2 and x >= width // 2:
                buf[off:off + 3] = bytes((0, 255, 0))
            elif y >= height // 2 and x < width // 2:
                buf[off:off + 3] = bytes((0, 0, 255))
            else:
                buf[off:off + 3] = bytes((255, 255, 0))
    path.write_bytes(_encode_stdlib_png(width, height, 2, 3, bytes(buf)))
    return path


def _inspect_png_pixel(png_bytes: bytes, x: int, y: int) -> tuple[tuple[int, int], tuple[int, int, int]]:
    """Decode PNG bytes and return ``((width, height), (r, g, b))`` using PIL if installed, else stdlib."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(png_bytes)) as im:
            rgb = im.convert("RGB")
            return rgb.size, rgb.getpixel((x, y))
    except ImportError:
        decoded = _decode_stdlib_png(png_bytes)
        assert decoded is not None
        w, h, _ct, bpp, pixels = decoded
        off = (y * w + x) * bpp
        return (w, h), (pixels[off], pixels[off + 1], pixels[off + 2])


def _make_minimal_pdf(path: Path, page_texts: list[str]) -> Path:
    """Create a valid multi-page PDF using PyMuPDF if installed, else minimal valid PDF bytes."""
    try:
        import fitz  # type: ignore[import-untyped]
        doc = fitz.open()
        for text in page_texts:
            page = doc.new_page()
            page.insert_text((72, 72), text)
        doc.save(str(path))
        doc.close()
        return path
    except ImportError:
        # Minimal syntactically valid PDF header + payload marker for stub/mock extraction tests.
        payload = json.dumps({"pages": page_texts}).encode("utf-8")
        path.write_bytes(b"%PDF-1.4\n% " + payload + b"\n%%EOF\n")
        return path


# ---------------------------------------------------------------------------
# 1. Offline-by-default & Tool Schema Tests
# ---------------------------------------------------------------------------


def test_offline_safe_by_default(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(ENV_ALLOW_LIVE_WEB, raising=False)
    monkeypatch.setenv("TAVILY_API_KEY", "secret-key-must-never-be-used")
    monkeypatch.setenv("DYNBENCH_SEARCH_URL", "https://search.example.com/api")

    session = WebToolSession()
    assert session.allow_network is False

    r_fetch = session.dispatch("web_fetch", {"url": "https://example.com/article"})
    assert r_fetch == {"ok": False, "error": "network_disabled"}

    r_search = session.dispatch("web_search", {"query": "benchmark methodology"})
    assert r_search == {"ok": False, "error": "network_disabled"}

    r_pdf = session.dispatch("pdf_extract", {"source": "https://example.com/paper.pdf"})
    assert r_pdf == {"ok": False, "error": "network_disabled"}

    # Env flag enables live web when allow_network is not explicitly False.
    monkeypatch.setenv(ENV_ALLOW_LIVE_WEB, "1")
    assert WebToolSession().allow_network is True
    assert WebToolSession(allow_network=False).allow_network is False


def test_tool_definitions_compatible_with_all_api_protocols():
    defs = tool_definitions()
    names = [d["name"] for d in defs]
    assert names == ["web_search", "web_fetch", "pdf_extract", "crop_and_zoom"]

    openai_chat = wire_tools("openai_compatible", defs)
    assert len(openai_chat) == 4
    assert all(t["type"] == "function" and "parameters" in t["function"] for t in openai_chat)

    openai_resp = wire_tools("openai_responses", defs)
    assert len(openai_resp) == 4
    assert all(t["type"] == "function" and "parameters" in t for t in openai_resp)

    anthropic = wire_tools("anthropic_messages", defs)
    assert len(anthropic) == 4
    assert all("input_schema" in t and "name" in t for t in anthropic)


# ---------------------------------------------------------------------------
# 2. Strict SSRF & NoDowngradeRedirect Security Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/admin",
        "http://127.255.255.254:8080/",
        "http://10.0.0.1/internal",
        "http://172.16.0.1/internal",
        "http://172.31.255.254/internal",
        "http://192.168.1.1/router",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/",
        "http://100.64.0.1/cgnat",
        "http://[::1]/loopback",
        "http://[fc00::1]/ula",
        "http://[fd12:3456::1]/ula",
        "http://[fe80::1]/link-local",
        "http://[::ffff:127.0.0.1]/mapped",
        "http://[::ffff:169.254.169.254]/mapped-meta",
        "http://localhost/secret",
        "https://api.localhost/secret",
        "http://localhost./fqdn",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://service.internal/health",
        "http://2130706433/decimal-loopback",
        "http://0x7f000001/hex-loopback",
        "http://127.1/shorthand-loopback",
        "file:///etc/passwd",
        "ftp://example.com/file.txt",
        "gopher://127.0.0.1:6379/_INFO",
        "javascript:alert(1)",
        "data:text/plain;base64,SGVsbG8=",
        "https://user:pass@example.com/private",
    ],
)
def test_ssrf_blocks_private_metadata_and_non_http_schemes(bad_url: str):
    with pytest.raises(SSRFBlockedError):
        validate_url(bad_url, resolve_dns=False)

    session = WebToolSession(allow_network=True, dns_resolver=lambda h, p: ["93.184.216.34"])
    out = session.dispatch("web_fetch", {"url": bad_url})
    assert out["ok"] is False
    assert out["error"] == "ssrf_blocked"
    assert session.audit_summary()["ssrf_blocks"] == 1


def test_ssrf_blocks_dns_rebinding_to_private_ip():
    with pytest.raises(SSRFBlockedError):
        validate_url(
            "https://rebind.example.com/data",
            resolve_dns=True,
            dns_resolver=lambda h, p: ["93.184.216.34", "10.0.0.42"],
        )

    assert is_blocked_ip("169.254.169.254") is True
    assert is_blocked_ip("fe80::1%lo0") is True
    assert is_blocked_ip("93.184.216.34") is False

    session = WebToolSession(
        allow_network=True,
        dns_resolver=lambda h, p: ["192.168.0.10"],
    )
    out = session.dispatch("web_fetch", {"url": "https://rebind.example.com/data"})
    assert out["ok"] is False
    assert out["error"] == "ssrf_blocked"


def test_no_downgrade_redirect_rules_and_auth_stripping():
    policy = BlockedReferencePolicy.from_spec(blocked_domains=["blocked.example.org"])
    handler = NoDowngradeRedirect(
        url_validator=lambda u: validate_url(u, resolve_dns=True, dns_resolver=lambda h, p: ["93.184.216.34"]),
        blocked_policy=policy,
    )

    # 1. HTTPS -> HTTP downgrade refused.
    req_https = urllib.request.Request("https://a.example.com/start", headers={"Authorization": "Bearer topsecret"})
    with pytest.raises(RedirectDowngradeError):
        handler.redirect_request(req_https, io.BytesIO(b""), 302, "Found", {}, "http://a.example.com/insecure")

    # 2. Redirect to private IP refused.
    with pytest.raises(SSRFBlockedError):
        handler.redirect_request(req_https, io.BytesIO(b""), 302, "Found", {}, "https://127.0.0.1/secret")

    # 3. Redirect to blocked reference refused.
    with pytest.raises(BlockedReferenceError):
        handler.redirect_request(req_https, io.BytesIO(b""), 302, "Found", {}, "https://sub.blocked.example.org/paper")

    # 4. Cross-host HTTPS -> HTTPS strips Authorization, Proxy-Authorization, and Cookie.
    req_cross = urllib.request.Request(
        "https://a.example.com/start",
        headers={
            "Authorization": "Bearer topsecret",
            "Proxy-Authorization": "Basic abc",
            "Cookie": "sid=123",
            "X-Keep": "yes",
        },
    )
    next_cross = handler.redirect_request(req_cross, io.BytesIO(b""), 302, "Found", {}, "https://b.example.com/dest")
    assert next_cross is not None
    assert not next_cross.has_header("Authorization")
    assert not next_cross.has_header("Proxy-authorization")
    assert not next_cross.has_header("Cookie")
    assert next_cross.get_header("X-keep") == "yes"

    # 5. Same-host HTTPS -> HTTPS preserves Authorization.
    req_same = urllib.request.Request("https://a.example.com/start", headers={"Authorization": "Bearer keepme"})
    next_same = handler.redirect_request(req_same, io.BytesIO(b""), 302, "Found", {}, "https://a.example.com/other")
    assert next_same is not None
    assert next_same.get_header("Authorization") == "Bearer keepme"


# ---------------------------------------------------------------------------
# 3. blocked_references Enforcement on Search, Fetch, and Redirects
# ---------------------------------------------------------------------------


def test_blocked_references_on_search_fetch_and_redirect():
    drb_blocked = {
        "title": "Hidden Survey of Quantum Compilers",
        "authors": ["A. Researcher"],
        "urls": ["https://papers.example.org/quantum-survey"],
    }

    def fake_search(query: str, max_results: int):
        return [
            {
                "title": "Official Overview",
                "url": "https://papers.example.org/quantum-survey?utm_source=test",
                "snippet": "Exact blocked URL with query param.",
            },
            {
                "title": "Mirror Copy",
                "url": "https://sub.forbidden.example.net/article",
                "snippet": "Blocked domain subdomain.",
            },
            {
                "title": "Reprint: Hidden Survey of Quantum Compilers (2025)",
                "url": "https://independent.example.com/reprint",
                "snippet": "Matches blocked title.",
            },
            {
                "title": "Independent Primary Benchmark Study",
                "url": "https://primary.example.com/study?api_key=supersecret&page=1",
                "snippet": "Legitimate independent source with empirical metrics.",
            },
        ]

    routes = {
        "https://short.example.com/go": {
            "status": 302,
            "location": "https://papers.example.org/quantum-survey/pdf",
        },
        "https://downgrade.example.com/go": {
            "status": 302,
            "location": "http://downgrade.example.com/plain",
        },
        "https://primary.example.com/study?api_key=supersecret": {
            "status": 200,
            "content_type": "text/html",
            "body": b"<html><head><script>evil()</script></head><body><h1>Study</h1><p>Result: 94.2% &amp; rising.</p></body></html>",
        },
    }

    session = WebToolSession(
        allow_network=True,
        blocked_references=json.dumps(drb_blocked),
        blocked_domains=["forbidden.example.net"],
        search_backend=fake_search,
        dns_resolver=lambda h, p: ["93.184.216.34"],
        opener_factory=lambda handler: _ScriptedOpener(handler, routes),  # type: ignore[arg-type]
    )

    # 1. web_search filters URL, domain, and title matches; keeps clean result and redacts secret param.
    s_out = session.dispatch("web_search", {"query": "quantum compilers", "max_results": 5})
    assert s_out["ok"] is True
    assert s_out["filtered_count"] == 3
    assert s_out["result_count"] == 1
    assert s_out["results"][0]["title"] == "Independent Primary Benchmark Study"
    assert "supersecret" not in s_out["results"][0]["url"]
    assert "api_key=%2A%2A%2A" in s_out["results"][0]["url"]

    # 2. web_fetch blocks direct blocked URL (even over http:// variant) and blocked domain.
    f_direct = session.dispatch("web_fetch", {"url": "http://papers.example.org/quantum-survey/"})
    assert f_direct["ok"] is False
    assert f_direct["error"] == "blocked_reference"

    f_dom = session.dispatch("web_fetch", {"url": "https://api.forbidden.example.net/v1"})
    assert f_dom["ok"] is False
    assert f_dom["error"] == "blocked_reference"

    # 3. web_fetch blocks redirect leading to a blocked reference!
    f_redir = session.dispatch("web_fetch", {"url": "https://short.example.com/go"})
    assert f_redir["ok"] is False
    assert f_redir["error"] == "blocked_reference"

    # 4. web_fetch blocks HTTPS -> HTTP downgrade redirect!
    f_down = session.dispatch("web_fetch", {"url": "https://downgrade.example.com/go"})
    assert f_down["ok"] is False
    assert f_down["error"] == "redirect_downgrade"

    # 5. Allowed URL fetches cleanly, strips HTML noise, and redacts secrets in output & audit log.
    f_ok = session.dispatch("web_fetch", {"url": "https://primary.example.com/study?api_key=supersecret", "max_chars": 200})
    assert f_ok["ok"] is True
    assert "evil()" not in f_ok["text"]
    assert "Result: 94.2% & rising." in f_ok["text"]
    assert "supersecret" not in f_ok["url"]
    assert "supersecret" not in json.dumps(session.audit_summary())

    # Audit log tracks pointer-only counts.
    audit = session.audit_summary()
    assert audit["tool_calls_count"] == 6
    assert audit["blocked_hits"] == 6  # 3 filtered search results + 3 blocked fetch attempts
    assert audit["ssrf_blocks"] == 1  # 1 redirect downgrade
    assert all("body" not in ev for ev in audit["events"])


def test_html_to_text_and_secret_redaction():
    raw = "<html><style>.a{color:red}</style><!-- comment --><p>Hello &amp; <b>world</b></p><script>x=1</script><div>Line 2</div></html>"
    assert html_to_text(raw) == "Hello & world\nLine 2"
    redacted = redact_url_secrets("https://example.com/api?token=abc123&q=hello&api_key=xyz")
    assert "abc123" not in redacted
    assert "xyz" not in redacted
    assert "q=hello" in redacted


# ---------------------------------------------------------------------------
# 4. crop_and_zoom & pdf_extract (with Path-Traversal Guards)
# ---------------------------------------------------------------------------


def test_crop_and_zoom_normalized_pixel_determinism_and_traversal(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.png"
    _make_synthetic_quadrant_png(outside)
    img_path = _make_synthetic_quadrant_png(workspace / "plaque.png", width=200, height=100)

    # Create a symlink inside workspace pointing outside workspace.
    escape_link = workspace / "escape.png"
    escape_link.symlink_to(outside)

    session = WebToolSession(workspace_root=workspace)

    # Normalized bbox covering bottom-right yellow quadrant [0.5, 0.5, 1.0, 1.0] at scale 2.0 -> 200x100 yellow.
    res1 = session.dispatch("crop_and_zoom", {"image_path": "plaque.png", "bbox": [0.5, 0.5, 1.0, 1.0], "scale": 2.0})
    res2 = session.dispatch("crop_and_zoom", json.dumps({"image_path": "plaque.png", "bbox": [0.5, 0.5, 1.0, 1.0], "scale": 2.0}))
    assert res1["ok"] is True
    assert res1["original_size"] == [200, 100]
    assert res1["crop_bbox_px"] == [100, 50, 200, 100]
    assert res1["output_size"] == [200, 100]
    assert res1["data_uri"].startswith("data:image/png;base64,")
    assert res1["data_uri"] == res2["data_uri"]
    assert res1["image_sha256"] == res2["image_sha256"]

    decoded = base64.b64decode(res1["data_uri"].split(",", 1)[1])
    size1, px1 = _inspect_png_pixel(decoded, 100, 50)
    assert size1 == (200, 100)
    assert px1 == (255, 255, 0)

    # Pixel bbox covering top-left red region [0, 0, 50, 25] at scale 3.0 -> 150x75 red.
    res_px = session.dispatch("crop_and_zoom", {"image_path": str(img_path), "bbox": [0, 0, 50, 25], "scale": 3.0})
    assert res_px["ok"] is True
    assert res_px["output_size"] == [150, 75]
    decoded_px = base64.b64decode(res_px["data_uri"].split(",", 1)[1])
    size_px, px_tl = _inspect_png_pixel(decoded_px, 10, 10)
    assert size_px == (150, 75)
    assert px_tl == (255, 0, 0)

    # Path traversal and symlink escape are blocked.
    assert session.dispatch("crop_and_zoom", {"image_path": "../outside.png", "bbox": [0, 0, 10, 10]})["error"] == "path_traversal_blocked"
    assert session.dispatch("crop_and_zoom", {"image_path": str(outside), "bbox": [0, 0, 10, 10]})["error"] == "path_traversal_blocked"
    assert session.dispatch("crop_and_zoom", {"image_path": "escape.png", "bbox": [0, 0, 10, 10]})["error"] == "path_traversal_blocked"

    # Invalid / inverted bbox rejected cleanly.
    assert session.dispatch("crop_and_zoom", {"image_path": "plaque.png", "bbox": [50, 50, 10, 10]})["error"] == "invalid_bbox"


def test_pdf_extract_local_pages_fallback_and_path_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside_pdf = _make_minimal_pdf(tmp_path / "secret.pdf", ["Top secret outside workspace"])
    inside_pdf = _make_minimal_pdf(
        workspace / "report.pdf",
        ["Alpha page one findings.", "Beta page two tables.", "Gamma page three appendix."],
    )
    escape_pdf = workspace / "link.pdf"
    escape_pdf.symlink_to(outside_pdf)

    session = WebToolSession(workspace_root=workspace)

    # Path traversal guards (relative, absolute, symlink, file:// scheme, missing workspace) always apply.
    assert session.dispatch("pdf_extract", {"source": "../secret.pdf"})["error"] == "path_traversal_blocked"
    assert session.dispatch("pdf_extract", {"source": str(outside_pdf)})["error"] == "path_traversal_blocked"
    assert session.dispatch("pdf_extract", {"source": "link.pdf"})["error"] == "path_traversal_blocked"
    assert session.dispatch("pdf_extract", {"source": f"file://{outside_pdf}"})["error"] == "ssrf_blocked"
    assert WebToolSession().dispatch("pdf_extract", {"source": "report.pdf"})["error"] == "workspace_not_configured"

    # Graceful fallback when neither backend is available.
    none_session = WebToolSession(workspace_root=workspace, pdf_backend="none")
    out_none = none_session.dispatch("pdf_extract", {"source": "report.pdf"})
    assert out_none["ok"] is False
    assert out_none["error"] == "pdf_backend_unavailable"

    # If neither fitz nor pypdf is installed in this venv, verify full page extraction via a fake pypdf module.
    has_real_pdf = False
    for mod_name in ("fitz", "pypdf"):
        try:
            __import__(mod_name)
            has_real_pdf = True
        except ImportError:
            pass
    if not has_real_pdf:
        class _FakePage:
            def __init__(self, txt: str):
                self._txt = txt

            def extract_text(self) -> str:
                return self._txt

        class _FakePdfReader:
            def __init__(self, stream: io.BytesIO):
                raw = stream.read().decode("utf-8", "replace")
                line = [ln for ln in raw.splitlines() if ln.startswith("% ")][0][2:]
                self.pages = [_FakePage(t) for t in json.loads(line)["pages"]]

        fake_pypdf = types.SimpleNamespace(PdfReader=_FakePdfReader)
        monkeypatch.setitem(sys.modules, "pypdf", fake_pypdf)

    # Extract specific pages.
    out = session.dispatch("pdf_extract", {"source": "report.pdf", "pages": [2, 3], "max_chars": 5000})
    assert out["ok"] is True
    assert out["total_pages"] == 3
    assert out["pages_extracted"] == [2, 3]
    assert "Beta page two tables." in out["text"]
    assert "Gamma page three appendix." in out["text"]
    assert "Alpha page one" not in out["text"]

    # Also verify pypdf backend explicitly when available (real or mocked).
    pypdf_session = WebToolSession(workspace_root=workspace, pdf_backend="pypdf")
    out_pypdf = pypdf_session.dispatch("pdf_extract", {"source": str(inside_pdf), "pages": "1", "max_chars": 5000})
    assert out_pypdf["ok"] is True
    assert out_pypdf["backend"] == "pypdf"
    assert "Alpha page one findings." in out_pypdf["text"]


# ---------------------------------------------------------------------------
# 5. Automatic Chunked Rubric Evaluation & Continuous Score Preservation
# ---------------------------------------------------------------------------


class _FnJudgeAdapter:
    def __init__(self, reply_fn):
        self.reply_fn = reply_fn
        self.lock = threading.Lock()
        self.seen_prompts: list[tuple[str, str]] = []

    def generate(self, task_input, spec, attempt):
        with self.lock:
            self.seen_prompts.append((task_input.task_id, task_input.question))
        out = self.reply_fn(task_input.task_id, task_input.question)
        if isinstance(out, ModelResponse):
            return out
        return ModelResponse(
            text=str(out),
            returned_model="fake-judge",
            usage={"input_tokens": 100, "output_tokens": 20},
            finish_reason="stop",
        )


def _make_judge_ctx(tmp_path: Path, reply_fn, options: dict | None = None):
    adapter = _FnJudgeAdapter(reply_fn)
    ep = type("E", (), {"config_id": "fake-judge", "model_name": "fake-judge", "family": "fake", "revision": "1"})()
    handle = ModelHandle(endpoint=ep, adapter=adapter, fingerprint="fake-judge-fp")
    ctx = RunContext(Path("."), tmp_path, judge=handle, options=dict(options or {}))
    return ctx, adapter


def test_chunked_100_criterion_rubric_exact_equivalence_and_concurrency(tmp_path: Path):
    assert DEFAULT_RUBRIC_CHUNK_SIZE == 25

    # Build 100 weighted rubrics (including positive and negative weights, like HealthBench / DRB-II).
    rubrics = [
        {"text": f"[dim] Criterion #{i:03d}", "weight": (3.0 if i % 5 == 0 else (-2.0 if i % 11 == 0 else 1.0))}
        for i in range(100)
    ]
    # Deterministic ground-truth boolean vector for all 100 items.
    expected_verdicts = [(i % 3 != 0) for i in range(100)]
    rubric_truth = {r["text"]: v for r, v in zip(rubrics, expected_verdicts)}

    template = (
        "Task: {question}\n"
        "<rubric_items count=\"{rubric_count}\">\n"
        "{rubric}\n"
        "</rubric_items>\n"
        "<report>{predicted_answer}</report>"
    )
    payload = {"question": "Evaluate a 100-rubric deep research report."}
    reference = {"rubrics": rubrics, "rubric_count": len(rubrics)}
    base_options = {
        "mode": "batch",
        "fields": {"question": "payload.question", "rubric_count": "reference.rubric_count"},
        "threshold": 0.5,
    }

    active = 0
    max_active = 0
    lock = threading.Lock()

    def judge_reply(tid: str, prompt: str) -> str:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.04)
        with lock:
            active -= 1
        # Parse the numbered rubric lines from the prompt and verify count matches chunk size!
        m_count = re.search(r'count="(\d+)"', prompt)
        assert m_count is not None
        declared_count = int(m_count.group(1))
        lines = re.findall(r"^\d+\.\s+(.+)$", prompt, flags=re.M)
        assert len(lines) == declared_count
        return json.dumps([rubric_truth[line] for line in lines])

    # Single-shot reference (chunking explicitly disabled with rubric_chunk_size=0).
    ctx_single, ad_single = _make_judge_ctx(tmp_path, judge_reply, options={"keep_answers": True})
    res_single = rubric_judge(
        "Detailed report.",
        reference,
        payload,
        {**base_options, "rubric_chunk_size": 0},
        ctx_single,
        "drb2:100",
        template,
    )

    # Automatic chunked evaluation (default chunk size 25 -> 4 chunks evaluated concurrently!).
    max_active = 0
    ctx_chunked, ad_chunked = _make_judge_ctx(tmp_path, judge_reply, options={"keep_answers": True})
    res_chunked = rubric_judge(
        "Detailed report.",
        reference,
        payload,
        base_options,
        ctx_chunked,
        "drb2:100",
        template,
    )

    # Verify chunking occurred into 4 chunks of 25 and ran concurrently.
    assert len(ad_single.seen_prompts) == 1
    assert len(ad_chunked.seen_prompts) == 4
    assert res_chunked["rubric_chunks"] == 4
    assert res_chunked["rubric_chunk_size"] == 25
    assert res_chunked["judge_parallel_workers"] == 4
    assert max_active >= 2
    assert res_chunked["judge_usage"] == {"input_tokens": 400, "output_tokens": 80}

    # Verify 100% mathematical equivalence across every scoring field!
    for key in (
        "passed",
        "score",
        "rubric_score",
        "rubric_gained_weight",
        "rubric_total_weight",
        "rubric_threshold",
        "rubric_satisfied",
        "rubric_items",
        "metric_kind",
        "judge_status",
    ):
        assert res_chunked[key] == res_single[key], f"mismatch on {key}"

    # Verify exact unrounded continuous float is preserved alongside rounded score.
    expected_gained = sum(r["weight"] for r, v in zip(rubrics, expected_verdicts) if v)
    expected_pos = sum(r["weight"] for r in rubrics if r["weight"] > 0)
    expected_raw = max(0.0, expected_gained / expected_pos)
    assert res_chunked["rubric_score"] == expected_raw
    assert res_chunked["score"] == round(expected_raw, 6)
    assert isinstance(res_chunked["rubric_score"], float)


def test_chunked_rubric_non_multiple_size_and_malformed_chunk_handling(tmp_path: Path):
    # 37 criteria -> chunks of 25 and 12 (typical DeepResearch-Bench-II task size).
    rubrics = [f"[info_recall] Fact {i}" for i in range(37)]
    template = '<rubric_items count="{rubric_count}">\n{rubric}\n</rubric_items>\n{predicted_answer}'
    payload = {"question": "Q"}
    reference = {"rubrics": rubrics, "rubric_count": 37}
    options = {
        "mode": "batch",
        "fields": {"question": "payload.question", "rubric_count": "reference.rubric_count"},
        "threshold": 0.6,
    }

    # Case 1: Clean 37-item chunked grading (25 + 12).
    seen_counts: list[int] = []

    def ok_reply(tid: str, prompt: str) -> str:
        n = int(re.search(r'count="(\d+)"', prompt).group(1))  # type: ignore[union-attr]
        seen_counts.append(n)
        return json.dumps([True] * n)

    ctx_ok, _ = _make_judge_ctx(tmp_path, ok_reply)
    res_ok = rubric_judge("Valid report", reference, payload, options, ctx_ok, "drb2:37", template)
    assert sorted(seen_counts) == [12, 25]
    assert res_ok["passed"] is True
    assert res_ok["score"] == 1.0
    assert res_ok["rubric_score"] == 1.0
    assert res_ok["rubric_items"] == 37
    assert res_ok["rubric_chunks"] == 2

    # Case 2: Malformed second chunk (wrong array length / prose) -> judge_unparsed, passed=None, cost merged!
    def bad_chunk_reply(tid: str, prompt: str) -> str:
        if tid.endswith("#0"):
            return json.dumps([True] * 25)
        return "Sorry, I cannot produce JSON for these items."

    ctx_bad, _ = _make_judge_ctx(tmp_path, bad_chunk_reply)
    res_bad = rubric_judge("Valid report", reference, payload, options, ctx_bad, "drb2:37", template)
    assert res_bad["passed"] is None
    assert res_bad["judge_status"] == "judge_unparsed"
    assert res_bad["rubric_items_judged"] == 25
    assert res_bad["rubric_chunks"] == 2
    assert res_bad["rubric_chunks_judged"] == 1
    assert res_bad["judge_usage"] == {"input_tokens": 200, "output_tokens": 40}

    # Case 3: Truncated chunk -> judge_truncated, passed=None.
    def trunc_reply(tid: str, prompt: str) -> ModelResponse:
        if tid.endswith("#0"):
            return ModelResponse("[true, true", "fake-judge", {"input_tokens": 50, "output_tokens": 50}, "length")
        return ModelResponse(json.dumps([True] * 12), "fake-judge", {"input_tokens": 50, "output_tokens": 10}, "stop")

    ctx_tr, _ = _make_judge_ctx(tmp_path, trunc_reply)
    res_tr = rubric_judge("Valid report", reference, payload, options, ctx_tr, "drb2:37", template)
    assert res_tr["passed"] is None
    assert res_tr["judge_status"] == "judge_truncated"
    assert res_tr["rubric_items_judged"] == 0
    assert res_tr["rubric_chunks_judged"] == 0
    assert res_tr["judge_usage"] == {"input_tokens": 100, "output_tokens": 60}


def test_per_item_rubric_preserves_exact_continuous_score_float(tmp_path: Path):
    """HealthBench-style per-item weighted rubric preserves exact unrounded float alongside rounded score."""
    rubrics = [
        {"text": "c1", "points": 9},
        {"text": "c2", "points": 8},
        {"text": "c3", "points": 4},
        {"text": "c4", "points": -10},
    ]
    template = "Q: {question}\nR: {rubric}\nA: {predicted_answer}"
    options = {
        "mode": "per-item",
        "weight_key": "points",
        "verdict": {"format": "word", "pass": ["YES"], "fail": ["NO"]},
        "threshold": 0.7,
    }
    answers = iter(["YES", "YES", "NO", "YES"])
    ctx, _ = _make_judge_ctx(tmp_path, lambda tid, p: next(answers))
    res = rubric_judge("Partial answer", {"rubrics": rubrics}, {"question": "Symptoms?"}, options, ctx, "hb:exact", template)
    assert res["passed"] is False
    assert res["score"] == round(7 / 21, 6)
    assert res["rubric_score"] == 7 / 21
    assert res["rubric_gained_weight"] == 7.0
    assert res["rubric_total_weight"] == 21.0
    assert res["rubric_threshold"] == 0.7
    assert res["metric_kind"] == "rubric"
