"""``dynbench console``: a read-only local web console over the repository and the state directory.

Serves the built docs site (``site/dist``, whose Console page polls this API) plus a JSON API, all GET.
Standard library only. Every answer is computed from files on request and cached for about two seconds.
Nothing here writes to the repository or the state directory. Secrets and ``DYNBENCH_PRIVATE_NAMES`` are
redacted from every text the API returns.

Implementation is decomposed into cohesive internal modules (``_console_common.py``, ``_console_data.py``,
``_console_api.py``, ``_console_server.py``); this module re-exports 100% of public and tested symbols.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, quote, unquote, urlparse

from ..benchmarks import board, feeds, ledgers
from ..core import privacy as privacy_lib
from ._console_api import _ConsoleApiMixin
from ._console_common import (
    ALLOWED_MEDIA_EXTS,
    AUDIO_EXTS,
    BASE,
    BROWSER_BUCKETS,
    IMAGE_EXTS,
    MARKDOWN_LIMIT,
    MAX_MEDIA_BYTES,
    RUNNING_WINDOW,
    SAFE_NAME,
    SECRET_PATTERNS,
    STALE_WORKER,
    SUMMARY_LIMIT,
    VIDEO_EXTS,
    WORKER_STATES,
    _clip,
    _extract_question_text,
    _extract_subtask,
    _fmt_rule,
    _index_journal_by_benchmark,
    _iso,
    _load_jsonl_rows,
    _mtime,
    _parse_time,
    _pid_alive,
    _read_json,
    _redact_obj,
    describe_event,
    journal_stats,
    private_names,
    redact,
    scan_log,
    tail_lines,
)
from ._console_data import _ConsoleDataMixin
from ._console_server import (
    FALLBACK,
    _etag_for,
    _etag_matches,
    build_site,
    make_handler,
    serve,
    site_is_stale,
)


class Console(_ConsoleDataMixin, _ConsoleApiMixin):
    """Aggregates repository files and the state directory into the console's JSON answers (read-only)."""

    def __init__(self, root: Path, state_dir: Path, *, cache_seconds: float = 2.0, names: list[str] | None = None,
                 clock: Callable[[], float] = time.time):
        self.root = Path(root).resolve()
        self.state = Path(state_dir).expanduser().resolve()
        self.cache_seconds = cache_seconds
        self.names = private_names(self.root) if names is None else names
        self.clock = clock
        self._cache: dict[str, tuple[float, object]] = {}
        self._files: dict[tuple, object] = {}
        self._lock = threading.Lock()

    # ---- caching
    def _cached(self, key: str, build: Callable[[], object]):
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < self.cache_seconds:
                return hit[1]
        value = build()
        with self._lock:
            self._cache[key] = (now, value)
        return value

    def _by_file(self, path: Path, build: Callable[[Path], object]):
        """``build(path)`` cached until the file's size or mtime changes (journals and logs can be large)."""
        try:
            stat = path.stat()
        except OSError:
            return build(path)
        key = (str(path), build.__name__, stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if key in self._files:
                return self._files[key]
        value = build(path)
        with self._lock:
            if len(self._files) > 512:
                self._files.clear()
            self._files[key] = value
        return value

    def _red(self, text) -> str:
        return redact(text if isinstance(text, str) else "", self.names)


__all__ = [
    "ALLOWED_MEDIA_EXTS", "AUDIO_EXTS", "BASE", "BROWSER_BUCKETS", "BaseHTTPRequestHandler", "Callable",
    "Console", "FALLBACK", "IMAGE_EXTS", "MARKDOWN_LIMIT", "MAX_MEDIA_BYTES", "Path", "RUNNING_WINDOW",
    "SAFE_NAME", "SECRET_PATTERNS", "STALE_WORKER", "SUMMARY_LIMIT", "ThreadingHTTPServer", "VIDEO_EXTS",
    "WORKER_STATES", "_clip", "_etag_for", "_etag_matches", "_extract_question_text", "_extract_subtask",
    "_fmt_rule", "_index_journal_by_benchmark", "_iso", "_load_jsonl_rows", "_mtime", "_parse_time",
    "_pid_alive", "_read_json", "_redact_obj", "board", "build_site", "datetime", "describe_event",
    "feeds", "hashlib", "journal_stats", "json", "ledgers", "make_handler", "mimetypes", "os", "parse_qs",
    "privacy_lib", "private_names", "quote", "re", "redact", "scan_log", "serve", "site_is_stale",
    "subprocess", "tail_lines", "threading", "time", "timezone", "unquote", "urlparse",
]
