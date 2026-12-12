"""``dynbench console``: a read-only local web console over the repository and the state directory.

Serves the built docs site (``site/dist``, whose Console page polls this API) plus a JSON API, all GET:

- ``/api/overview``   headline counts, repository HEAD and recent commits, an activity timeline;
- ``/api/benchmarks`` lifecycle stages, certify state, level, coverage and dispatch state of every benchmark
  (the same rules as the published status page: ``dynbench.benchmarks.board``), plus a benchmark × model
  pass matrix from the run journals; ``?lang=en`` translates repository text from ``configs/i18n/en.json``;
- ``/api/pipeline``   the six-stage post-onboarding lifecycle summary (live twin of ``pipeline.json``);
- ``/api/dispatch``   onboarding waves and their workers from ``<state>/dispatch/<wave>/`` (contract in
  ``docs/arch/console.md``); older ``round-N`` folders without ``wave.json`` are listed as historical rounds;
- ``/api/dispatch/<wave>/<worker>/log?tail=200``  the last lines of a worker's log, summarised and redacted;
- ``/api/dispatch/<wave>/<name>/report``  a worker's report (or a round's Markdown file), redacted;
- ``/api/dispatch/<wave>/<worker>/notes``  the worker's ``worker-notes.md``, redacted;
- ``/api/runs``       evaluation runs from ``<state>/service-runs/*/`` and ``<state>/journals/*.jsonl``;
- ``/api/plan``       stages and items of ``docs/roadmap/product_plan.md`` and the implementation checklist.

Standard library only. Every answer is computed from files on request and cached for about two seconds.
Nothing here writes to the repository or the state directory. Secrets (``sk-…``, bearer tokens, ``hf_…``,
``KEY=value`` pairs) and the names in ``DYNBENCH_PRIVATE_NAMES`` are redacted from every text the API returns.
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

BASE = "/dynbench/"
RUNNING_WINDOW = 120  # a journal or log written in the last two minutes counts as a live run
STALE_WORKER = 600  # a running worker whose status has not changed for ten minutes is flagged
WORKER_STATES = ("queued", "running", "certifying", "done", "failed", "blocked")
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SUMMARY_LIMIT = 2000
MARKDOWN_LIMIT = 60_000
BROWSER_BUCKETS = ("all", "solved", "blocked", "capability", "defect", "untested")
ALLOWED_MEDIA_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
    ".wav", ".mp3", ".flac", ".ogg", ".m4a",
    ".mp4", ".webm", ".mov",
})
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
AUDIO_EXTS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".m4a"})
VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov"})
MAX_MEDIA_BYTES = 32 * 1024 * 1024  # 32 MB cap so oversized local video assets cannot OOM the console server

# --- Redaction -----------------------------------------------------------------------------------------------

SECRET_PATTERNS = [
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{8,}"), "sk-***"),
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1 ***"),
    (re.compile(r"\bhf_[A-Za-z0-9]{8,}"), "hf_***"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"), "gh_***"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "AIza***"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{8,}"), "xox***"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}"), "jwt***"),
    (re.compile(r"\bDYNBENCH_CANARY_[A-Za-z0-9_-]+"), "DYNBENCH_CANARY_***"),
    (re.compile(r"\b(?:vps-[a-z0-9]+-|openlux-)", re.I), "[gateway]-"),
    (re.compile(r"/mnt/Data/"), "[private-path]/"),
    # NAME_KEY=value, NAME_TOKEN: value, "api_key": "value", 'api_key': 'value', password=value ...
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:API[_-]?KEY|TOKEN|SECRET|PASSWORD|PASSWD|ACCESS[_-]?KEY|PRIVATE[_-]?KEY))"
                r"([\"']?\s*[=:]\s*[\"']?)(?![\"']?\*\*\*)([^\s\"',;}{]{6,})"), r"\1\2***"),
]


def private_names(root: Path | None = None) -> list[str]:
    """Machine and account names that must not be shown (``DYNBENCH_PRIVATE_NAMES``, shell or ``.env``)."""
    return privacy_lib.private_names(root=root)


def _fmt_rule(rule_obj: dict) -> str:
    rule = rule_obj.get("rule") or ""
    return rule.replace("{target}", str(rule_obj["target"])) if rule_obj.get("target") is not None else rule


def redact(text: str, names: list[str] | None = None) -> str:
    """``text`` with secrets and private names replaced."""
    if not text:
        return text
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    if names:
        text = re.sub(rf"\b(?:{'|'.join(map(re.escape, names))})\b", "[private]", text, flags=re.I)
    return text


# --- Small file helpers --------------------------------------------------------------------------------------

def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def _parse_time(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)  # -0800 -> -08:00
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def tail_lines(path: Path, count: int, block: int = 1 << 16) -> list[str]:
    """The last ``count`` lines of a file without reading all of it."""
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            data, pos = b"", size
            while pos > 0 and data.count(b"\n") <= count:
                step = min(block, pos)
                pos -= step
                stream.seek(pos)
                data = stream.read(step) + data
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[-count:] if count else []


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (ValueError, TypeError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _clip(text, limit: int) -> str:
    text = text if isinstance(text, str) else ""
    return text if len(text) <= limit else text[:limit - 1] + "…"


# --- Codex event logs ----------------------------------------------------------------------------------------

def describe_event(event: dict) -> dict:
    """One ``codex exec --json`` event as {type, kind, text} for the log panel; unknown events keep their type."""
    kind = event.get("type", "?")
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    itype = item.get("type", "")
    text = ""
    if kind.startswith("item."):
        if itype == "agent_message":
            text = item.get("text", "")
        elif itype == "reasoning":
            text = item.get("text", "") or item.get("summary", "")
        elif itype == "command_execution":
            text = f"$ {item.get('command', '')}"
            if item.get("exit_code") is not None:
                text += f"  → exit {item['exit_code']}"
            output = item.get("aggregated_output")
            if kind == "item.completed" and output:
                text += "\n" + _clip(output.strip(), 600)
        elif itype == "file_change":
            changes = item.get("changes") or []
            text = ", ".join(f"{c.get('kind', '')} {c.get('path', '')}".strip() for c in changes if isinstance(c, dict))
        elif itype == "mcp_tool_call":
            text = f"{item.get('server', '')}.{item.get('tool', '')} {item.get('status', '')}".strip()
        elif itype in ("todo_list",):
            text = "; ".join(f"{'✓' if t.get('completed') else '·'} {t.get('text', '')}" for t in item.get("items") or [])
        else:  # error items carry a message; unknown items keep their type
            text = item.get("text", "") or item.get("message", "") or itype
    elif kind == "turn.completed":
        usage = event.get("usage") or {}
        text = ", ".join(f"{k} {v}" for k, v in usage.items() if isinstance(v, (int, float)))
    elif kind in ("error", "turn.failed"):
        error = event.get("error")
        text = event.get("message") or (error.get("message") if isinstance(error, dict) else error) or ""
    elif kind == "thread.started":
        text = event.get("thread_id", "")
    return {"type": kind, "kind": itype or None, "text": _clip(str(text), 4000)}


def scan_log(path: Path) -> dict:
    """Turns, tool calls and the last agent message of a whole codex log (used when status.json lacks them)."""
    turns = tools = 0
    last = ""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if '"type"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("type")
                if kind == "turn.started":
                    turns += 1
                elif kind == "item.completed":
                    item = event.get("item") or {}
                    if item.get("type") in ("command_execution", "mcp_tool_call", "file_change"):
                        tools += 1
                    elif item.get("type") == "agent_message":
                        last = item.get("text", "") or last
    except OSError:
        pass
    return {"turns": turns, "tool_calls": tools, "last_message": last}


# --- The console ---------------------------------------------------------------------------------------------

class Console:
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

    # ---- repository
    def _loader(self, lang: str):
        plain = board.json_loader(self.root)
        if lang == "zh":
            return plain
        table = (_read_json(self.root / "configs" / "i18n" / f"{lang}.json") or {}).get("strings", {})
        translated = ("configs/inventory.json", "configs/benchmarks/tracker.json")
        return lambda path: board.translate(plain(path), table) if path in translated else plain(path)

    def _git(self, *args: str) -> str:
        try:
            out = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return ""
        return out.stdout if out.returncode == 0 else ""

    def repo(self) -> dict:
        def build():
            log = self._git("log", "-20", "--format=%H%x1f%cI%x1f%an%x1f%s")
            commits = []
            for line in log.splitlines():
                parts = line.split("\x1f")
                if len(parts) == 4:
                    commits.append({"sha": parts[0][:10], "date": parts[1], "author": self._red(parts[2]),
                                    "subject": self._red(parts[3])})
            return {"branch": self._git("rev-parse", "--abbrev-ref", "HEAD").strip() or None,
                    "head": self._git("rev-parse", "--short=10", "HEAD").strip() or None,
                    "dirty": bool(self._git("status", "--porcelain", "--untracked-files=no").strip()),
                    "commits": commits}
        return self._cached("repo", build)

    # ---- benchmarks
    def benchmarks(self, lang: str = "zh") -> dict:
        lang = lang if lang in ("zh", "en") else "zh"
        return self._cached(f"benchmarks:{lang}", lambda: self._benchmarks(lang))

    def _benchmarks(self, lang: str) -> dict:
        load = self._loader(lang)
        try:
            entries = board.catalog_entries(self.root, load)
            desktop = load("configs/platforms/desktop.json")
            catalog = board.catalog_rows(self.root, load, entries, desktop)
            status = board.benchmark_status(self.root, load, entries, catalog)
            lifecycle = board.lifecycle(load, status)
        except SystemExit as error:  # an invalid tracker: say so instead of failing the whole console
            return {"error": str(error), "status": [], "lifecycle": None, "groups": [], "funnel": [], "matrix": None}
        except (OSError, KeyError, ValueError) as error:
            return {"error": f"{type(error).__name__}: {error}", "status": [], "lifecycle": None, "groups": [],
                    "funnel": [], "matrix": None}
        inventory = load("configs/inventory.json")
        keep = ("id", "name", "status", "catalog", "upstream", "note", "year", "tasks", "tier", "priority")
        groups = [{"id": g.get("id"), "title": g.get("title"), "summary": g.get("summary"),
                   "items": [{k: item.get(k) for k in keep} for item in g.get("items", [])]}
                  for g in inventory.get("benchmarks", [])]
        workers = {}
        for wave in self.dispatch()["waves"]:
            for worker in wave["workers"]:
                for key in {worker.get("benchmark"), worker.get("final_id")} - {None}:
                    workers.setdefault(key, []).append({"wave": wave["wave"], "id": worker["id"], "state": worker["state"],
                                                        "certify": (worker.get("certify") or {}).get("result")})
        return {"status": status, "catalog": catalog, "entries": entries, "lifecycle": lifecycle, "groups": groups,
                "funnel": board.funnel(lifecycle, status), "matrix": self.matrix(), "workers": workers,
                "catalog_entries": len(entries)}

    def benchmarks_index(self, lang: str = "zh") -> dict:
        lang = lang if lang in ("zh", "en") else "zh"

        def build():
            bench = self.benchmarks(lang)
            if bench.get("error"):
                return {
                    "schema": feeds.INDEX_SCHEMA,
                    "lang": lang,
                    "generated_at": _iso(self.clock()),
                    "error": bench["error"],
                    "stages": {},
                    "access": {},
                    "new_kinds": {},
                    "funnel": [],
                    "counts": {"total": 0, "onboarded": 0, "catalog_entries": 0, "certified": 0, "tasks_total": 0,
                               "stages": {}, "levels": [0, 0, 0, 0, 0], "coverage": [0, 0, 0], "dispatch": {}},
                    "items": [],
                }
            caps = _read_json(self.root / "configs" / "capabilities.json") or {}
            led = self.ledgers()
            return feeds.build_benchmarks_index(
                bench["status"],
                bench["lifecycle"],
                bench["groups"],
                bench["funnel"],
                lang,
                generated_at=_iso(self.clock()) or "",
                workers=bench.get("workers"),
                entries=bench.get("entries"),
                capabilities=caps,
                accel=led["acceleration"],
                errata=led["errata"],
                sota=self.public_sota(),
            )

        return self._cached(f"benchmarks_index:{lang}", build)

    # ---- lifecycle data: errata/acceleration ledgers and the maintainer-committed public SOTA snapshot
    def ledgers(self) -> dict:
        """``{acceleration, errata, error}`` from ``configs/benchmarks/*.json``; empty lists when absent or invalid."""
        def build():
            try:
                return {"acceleration": ledgers.load_acceleration(self.root, missing_ok=True),
                        "errata": ledgers.load_errata(self.root, missing_ok=True), "error": None}
            except (OSError, ValueError) as error:  # say so instead of failing the whole console
                return {"acceleration": [], "errata": [], "error": f"{type(error).__name__}: {error}"}

        return self._cached("ledgers", build)

    def public_sota(self) -> dict:
        def build():
            try:
                return feeds.load_public_sota(self.root)
            except (OSError, ValueError) as error:
                empty = feeds.load_public_sota(self.root / "__missing__")
                return {**empty, "error": f"{type(error).__name__}: {error}"}

        return self._cached("public_sota", build)

    def pipeline(self) -> dict:
        """Live twin of ``pipeline.json``."""
        def build():
            bench = self.benchmarks("zh")
            led = self.ledgers()
            cov = _read_json(self.root / "results" / "coverage" / "summary.json")
            return feeds.build_pipeline(
                bench.get("status") or [],
                self.benchmarks_index("zh").get("items") or [],
                led["acceleration"],
                led["errata"],
                self.public_sota(),
                cov if isinstance(cov, dict) else None,
                generated_at=_iso(self.clock()) or "",
                entries=bench.get("entries"),
            )

        return self._cached("pipeline", build)

    def _benchmark_detail_bundles(self) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
        def build():
            zh, en = self.benchmarks("zh"), self.benchmarks("en")
            if zh.get("error") or not zh.get("lifecycle"):
                return {}, {}, {}
            en_lc = en.get("lifecycle") or zh["lifecycle"]
            en_groups = en.get("groups") or zh["groups"]
            caps = _read_json(self.root / "configs" / "capabilities.json") or {}
            return feeds.build_benchmark_detail_bundles(
                zh["status"],
                zh.get("catalog") or [],
                zh["lifecycle"],
                en_lc,
                zh["groups"],
                en_groups,
                workers=zh.get("workers"),
                entries=zh.get("entries"),
                capabilities=caps,
                accel=self.ledgers()["acceleration"],
                errata=self.ledgers()["errata"],
                sota=self.public_sota(),
                generated_at=_iso(self.clock()) or "",
                repo_head=self.repo().get("head"),
                repo_url=str((_read_json(self.root / "configs" / "inventory.json") or {}).get("repo") or ""),
                root=self.root,
            )

        return self._cached("benchmark_detail_bundles", build)

    def _benchmark_details(self) -> dict[str, dict]:
        return self._benchmark_detail_bundles()[0]

    def benchmark_detail(self, bid: str) -> dict:
        if not SAFE_NAME.match(bid):
            raise LookupError("bad benchmark id")
        detail = self._benchmark_details().get(bid)
        if detail is None:
            raise LookupError(f"no benchmark {bid}")
        return detail

    def benchmark_protocol(self, bid: str) -> dict:
        if not SAFE_NAME.match(bid):
            raise LookupError("bad benchmark id")
        doc = self._benchmark_detail_bundles()[1].get(bid)
        if doc is None:
            raise LookupError(f"no protocol feed for {bid}")
        return doc

    def benchmark_engineering(self, bid: str) -> dict:
        if not SAFE_NAME.match(bid):
            raise LookupError("bad benchmark id")
        doc = self._benchmark_detail_bundles()[2].get(bid)
        if doc is None:
            raise LookupError(f"no engineering feed for {bid}")
        return doc

    def sota_fail_index(self) -> dict:
        def build():
            zh, en = self.benchmarks("zh"), self.benchmarks("en")
            en_groups = en.get("groups") or zh.get("groups") or []
            return feeds.build_sota_showcase(
                self.public_sota(),
                zh.get("status") or [],
                zh.get("catalog") or [],
                zh.get("groups") or [],
                en_groups,
                entries=zh.get("entries"),
                errata=self.ledgers()["errata"],
                generated_at=_iso(self.clock()) or "",
            )

        return self._cached("sota_fail_index", build)

    def benchmark_tasks(self, bid: str, shard: int = 0) -> dict:
        if not SAFE_NAME.match(bid):
            raise LookupError("bad benchmark id")
        detail = self._benchmark_details().get(bid)
        if detail is None:
            raise LookupError(f"no benchmark {bid}")
        eng = self._benchmark_detail_bundles()[2].get(bid) or {}
        has_tasks = bool((eng.get("evolution") or {}).get("tasks_file") or (detail.get("evolution") or {}).get("tasks_file"))
        if detail.get("stage") != "onboarded" or not has_tasks:
            raise LookupError(f"no public SOTA tasks for {bid}")
        shards = feeds.build_benchmark_task_index(
            bid,
            detail.get("entry_ids") or [],
            self.public_sota(),
            generated_at=_iso(self.clock()) or "",
        )
        if not shards or shard < 0 or shard >= len(shards):
            raise LookupError(f"no public SOTA tasks for {bid} (shard {shard})")
        return shards[shard]

    # ---- live local Q&A browser (read-only localhost runtime; never written to git/static dist)
    def _resolve_benchmark_scope(self, bid: str) -> tuple[str, list[str], dict[str, dict], dict | None]:
        """Resolve a family id or catalog entry id to ``(bid, entry_ids, raw_by_id, detail_or_none)``."""
        if not SAFE_NAME.match(bid):
            raise LookupError("bad benchmark id")
        bench = self.benchmarks("zh")
        raw_entries = bench.get("entries") or []
        raw_by_id = {str(e["benchmark_id"]): e for e in raw_entries if isinstance(e, dict) and e.get("benchmark_id")}
        detail = self._benchmark_details().get(bid)
        if detail is not None:
            eids = [str(cid) for cid in (detail.get("entry_ids") or []) if cid]
            return bid, eids, raw_by_id, detail
        if bid in raw_by_id:
            return bid, [bid], raw_by_id, None
        raise LookupError(f"no benchmark {bid}")

    def _local_tasks_file(self, bid: str, cid: str, raw_entry: dict | None) -> Path | None:
        candidates: list[Path] = [
            self.root / "data" / "benchmarks" / cid / "tasks.jsonl",
            self.root / "data" / "benchmarks" / bid / "tasks.jsonl",
        ]
        if isinstance(raw_entry, dict):
            resolved = board._resolve_tasks_file(self.root, raw_entry)
            if resolved is not None:
                candidates.append(resolved)
        candidates.append(self.root / "benchmarks" / cid / "tasks.jsonl")
        for path in candidates:
            if path.is_file():
                return path
        return None

    def _local_journal_files(self) -> list[tuple[str, Path]]:
        out: list[tuple[str, Path]] = []
        service = self.state / "service-runs"
        if service.is_dir():
            for folder in sorted(p for p in service.iterdir() if p.is_dir()):
                jpath = folder / "journal.jsonl"
                if jpath.is_file():
                    out.append((folder.name, jpath))
        journals = self.state / "journals"
        if journals.is_dir():
            for path in sorted(journals.glob("*.jsonl")):
                out.append((path.stem, path))
        if self.state.is_dir():
            for path in sorted(self.state.glob("*.jsonl")):
                if path.name != "events.jsonl":
                    out.append((path.stem, path))
        return out

    def _local_sota_states(self, entry_ids: list[str]) -> dict[tuple[str, str], dict]:
        """Merge local ``<state>/sota-state/tasks/*.jsonl`` and public ``results/sota/tasks/*.jsonl``."""
        states: dict[tuple[str, str], dict] = {}
        pub = self.public_sota()
        for cid in entry_ids:
            for row in (pub.get("tasks") or {}).get(cid) or []:
                tid = str(row.get("task_id") or "")
                if tid:
                    states[(cid, tid)] = dict(row)
        local_dir = self.state / "sota-state" / "tasks"
        if local_dir.is_dir():
            for cid in entry_ids:
                shard = local_dir / f"{cid}.jsonl"
                if not shard.is_file():
                    continue
                for row in self._by_file(shard, _load_jsonl_rows):
                    tid = str(row.get("task_id") or "")
                    if tid:
                        states[(cid, tid)] = dict(row)
        return states

    def _errata_by_task(self, entry_ids: list[str]) -> dict[str, list[dict]]:
        id_set = set(entry_ids)
        by_tid: dict[str, list[dict]] = {}
        for rec in self.ledgers().get("errata") or []:
            if not (id_set & set(rec.get("benchmark_ids") or [])):
                continue
            for ref in rec.get("task_refs") or []:
                tid = str(ref.get("task_id") or "")
                if tid:
                    cat = str(rec.get("defect_category") or "")
                    by_tid.setdefault(tid, []).append({
                        "id": str(rec.get("id") or ""),
                        "category": cat,
                        "defect_category": cat,
                        "kind": ledgers.errata_kind(cat),
                        "disposition": str(ref.get("disposition") or "excluded"),
                        "root_cause": str(rec.get("root_cause") or ""),
                        "resolution": str(rec.get("resolution") or ""),
                    })
        return by_tid

    def _collect_journal_rows_for(self, entry_ids: list[str]) -> dict[tuple[str, str], list[dict]]:
        id_set = set(entry_ids)
        grouped: dict[tuple[str, str], list[dict]] = {}
        for run_id, jpath in self._local_journal_files():
            by_bench = self._by_file(jpath, _index_journal_by_benchmark)
            for cid in id_set:
                for row in by_bench.get(cid) or []:
                    tid = str(row.get("task_id") or "")
                    if not tid:
                        continue
                    grouped.setdefault((cid, tid), []).append({"_run_id": run_id, **row})
        return grouped

    def _media_root_for(self, cid: str) -> Path:
        return (self.root / "data" / "benchmarks" / cid).resolve()

    def _media_roots_for(self, cids: list[str]) -> list[tuple[Path, Path]]:
        """Ordered ``(candidate_dir, confinement_root)`` pairs for read-only local media lookup."""
        data_root = (self.root / "data" / "benchmarks").resolve()
        bench_root = (self.root / "benchmarks").resolve()
        assets_root = (self.state / "cache" / "assets").resolve()
        roots: list[tuple[Path, Path]] = []
        seen: set[Path] = set()
        for cid in cids:
            if not SAFE_NAME.match(cid):
                continue
            for bdir, confine in (
                ((self.root / "data" / "benchmarks" / cid).resolve(), data_root),
                ((self.root / "benchmarks" / cid).resolve(), bench_root),
                ((self.state / "cache" / "assets" / cid).resolve(), assets_root),
            ):
                if bdir.is_relative_to(confine) and bdir not in seen:
                    seen.add(bdir)
                    roots.append((bdir, confine))
        if assets_root not in seen:
            roots.append((assets_root, assets_root))
        return roots

    def _extract_media_items(self, bid: str, cid: str, payload: dict, *, multi_entry: bool = False) -> list[dict]:
        """Find local media paths referenced in a task payload, confined to benchmark/asset roots."""
        found_raw: list[tuple[str, str]] = []
        seen_paths: set[str] = set()

        def _consider(val: object, hint_kind: str = "") -> None:
            if isinstance(val, str):
                text = val.strip()
                if not text or "://" in text or text.startswith("data:"):
                    return
                if "\x00" in text or "\\" in text or text.startswith("/") or Path(text).is_absolute():
                    return
                if ".." in Path(text).parts:
                    return
                ext = Path(text).suffix.lower()
                if ext not in ALLOWED_MEDIA_EXTS:
                    return
                rel = text
                while rel.startswith("./"):
                    rel = rel[2:]
                for prefix in (
                    f"data/benchmarks/{cid}/",
                    f"data/benchmarks/{bid}/",
                    f"benchmarks/{cid}/",
                    f"benchmarks/{bid}/",
                ):
                    if rel.startswith(prefix):
                        rel = rel[len(prefix):]
                        break
                while rel.startswith("./"):
                    rel = rel[2:]
                if not rel or rel in seen_paths or rel.startswith("/") or "\\" in rel or ".." in Path(rel).parts:
                    return
                seen_paths.add(rel)
                kind = (
                    "image" if ext in IMAGE_EXTS
                    else ("audio" if ext in AUDIO_EXTS else ("video" if ext in VIDEO_EXTS else (hint_kind or "file")))
                )
                found_raw.append((kind, rel))
            elif isinstance(val, list):
                for item in val[:32]:
                    _consider(item, hint_kind)
            elif isinstance(val, dict):
                for dk, dv in val.items():
                    if str(dk) in ("path", "file", "filename", "image", "images", "audio", "video", "screenshot", "local_path"):
                        _consider(dv, hint_kind or str(dk))
                    elif isinstance(dv, (dict, list)):
                        _consider(dv, hint_kind)

        for key in ("image", "images", "screenshot", "screenshots", "audio", "audios", "video", "videos", "media", "_assets"):
            if key in payload:
                _consider(payload.get(key), key.rstrip("s"))

        items: list[dict] = []
        lookup_cids = [cid] if bid == cid else [cid, bid]
        base_dirs = self._media_roots_for(lookup_cids)
        emit_cid = cid != bid or multi_entry
        for kind, rel in found_raw[:24]:
            exists = False
            for base_dir, confine in base_dirs:
                try:
                    cand = (base_dir / rel).resolve()
                    if cand.is_relative_to(base_dir) and cand.is_relative_to(confine) and cand.is_file():
                        exists = True
                        break
                except OSError:
                    continue
            url = f"/api/benchmarks/{quote(bid, safe='')}/media?path={quote(rel, safe='')}"
            if emit_cid:
                url += f"&catalog_id={quote(cid, safe='')}"
            entry_item: dict[str, object] = {
                "kind": kind,
                "path": rel,
                "url": url,
                "exists": exists,
            }
            if emit_cid:
                entry_item["catalog_id"] = cid
            items.append(entry_item)
        return items

    def _classify_browser_task(
        self,
        *,
        sota_rec: dict | None,
        errata_refs: list[dict],
        journal_rows: list[dict],
        bench_blocked: bool,
    ) -> tuple[str, str]:
        sota_status = str((sota_rec or {}).get("status") or "")
        if sota_status == "disputed":
            return "defect", "disputed"
        non_env_errata = [e for e in errata_refs if e.get("kind") != "environment"]
        if non_env_errata:
            return "defect", str(non_env_errata[0].get("disposition") or "excluded")
        if sota_status in ("active", "candidate"):
            return "capability", sota_status
        if sota_status == "graduated":
            return "solved", "graduated"
        if any(r.get("passed") is True for r in journal_rows):
            return "solved", "passed"
        if any(e.get("kind") == "environment" for e in errata_refs):
            return "blocked", "environment_blocked"
        if journal_rows and all(r.get("passed") is None for r in journal_rows):
            return "blocked", "unscored"
        if any(r.get("passed") is False for r in journal_rows):
            return "failed", "failed"
        if bench_blocked:
            return "blocked", "benchmark_blocked"
        return "untested", "untested"

    def _build_browser_records(self, bid: str) -> tuple[list[str], bool, list[dict]]:
        """Assemble merged task records from local tasks.jsonl, journals, sota-state, and errata (cached)."""
        def build() -> tuple[list[str], bool, list[dict]]:
            resolved_bid, entry_ids, raw_by_id, detail = self._resolve_benchmark_scope(bid)
            bench_blocked = bool(detail and detail.get("rung") == "blocked")
            sota_states = self._local_sota_states(entry_ids)
            errata_by_tid = self._errata_by_task(entry_ids)
            journal_by_key = self._collect_journal_rows_for(entry_ids)
            multi_entry = len(entry_ids) > 1

            records: list[dict] = []
            seen_keys: set[tuple[str, str]] = set()
            any_materialized = False

            for cid in entry_ids:
                raw_ent = raw_by_id.get(cid)
                req_mods = [m for m in ((raw_ent or {}).get("requires") or {}).get("model") or [] if m in ("text", "image", "audio", "video")]
                tpath = self._local_tasks_file(resolved_bid, cid, raw_ent)
                if tpath is not None:
                    any_materialized = True
                    for raw_row in self._by_file(tpath, _load_jsonl_rows):
                        raw_tid = raw_row.get("task_id") if raw_row.get("task_id") is not None else raw_row.get("id")
                        if raw_tid is None:
                            continue
                        tid = str(raw_tid)
                        key = (cid, tid)
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        payload = raw_row.get("payload") if isinstance(raw_row.get("payload"), dict) else raw_row
                        media = self._extract_media_items(resolved_bid, cid, payload, multi_entry=multi_entry)
                        mods = list(req_mods)
                        for m in media:
                            if m["kind"] in ("image", "audio", "video") and m["kind"] not in mods:
                                mods.append(m["kind"])
                        if not mods:
                            mods = ["text"]
                        jrows = journal_by_key.get(key) or []
                        sota_rec = sota_states.get(key)
                        erefs = errata_by_tid.get(tid) or []
                        bucket, status = self._classify_browser_task(
                            sota_rec=sota_rec, errata_refs=erefs, journal_rows=jrows, bench_blocked=bench_blocked,
                        )
                        is_sota_cand = str((sota_rec or {}).get("status") or "") in ("active", "candidate")
                        q_text = _extract_question_text(raw_row)
                        records.append({
                            "catalog_id": cid,
                            "task_id": tid,
                            "bucket": bucket,
                            "status": status,
                            "is_sota_candidate": is_sota_cand,
                            "subtask": _extract_subtask(raw_row),
                            "question": q_text,
                            "question_preview": _clip(" ".join(q_text.split()), 240),
                            "modalities": mods,
                            "has_reference": raw_row.get("reference") is not None or any(
                                k in raw_row for k in ("reference_answer", "expected", "rubric", "test", "tests")
                            ),
                            "has_media": bool(media) or any(m in ("image", "audio", "video") for m in mods),
                            "media": media,
                            "raw_row": raw_row,
                            "sota_rec": sota_rec,
                            "errata_refs": erefs,
                            "journal_rows": jrows,
                            "materialized": True,
                        })

            # Include tasks known from local journals or sota-state even when tasks.jsonl is not materialized locally
            extra_keys = sorted((set(journal_by_key) | set(sota_states)) - seen_keys)
            for cid, tid in extra_keys:
                raw_ent = raw_by_id.get(cid)
                req_mods = [m for m in ((raw_ent or {}).get("requires") or {}).get("model") or [] if m in ("text", "image", "audio", "video")] or ["text"]
                jrows = journal_by_key.get((cid, tid)) or []
                sota_rec = sota_states.get((cid, tid))
                erefs = errata_by_tid.get(tid) or []
                bucket, status = self._classify_browser_task(
                    sota_rec=sota_rec, errata_refs=erefs, journal_rows=jrows, bench_blocked=bench_blocked,
                )
                is_sota_cand = str((sota_rec or {}).get("status") or "") in ("active", "candidate")
                records.append({
                    "catalog_id": cid,
                    "task_id": tid,
                    "bucket": bucket,
                    "status": status,
                    "is_sota_candidate": is_sota_cand,
                    "subtask": None,
                    "question": "",
                    "question_preview": "",
                    "modalities": req_mods,
                    "has_reference": False,
                    "has_media": any(m in ("image", "audio", "video") for m in req_mods),
                    "media": [],
                    "raw_row": None,
                    "sota_rec": sota_rec,
                    "errata_refs": erefs,
                    "journal_rows": jrows,
                    "materialized": False,
                })

            return entry_ids, any_materialized, records

        return self._cached(f"browser_records:{bid}", build)

    def _read_trace_fallback(self, trace_file: object) -> tuple[str | None, str | None]:
        """Confined read-only fallback for assistant/judge text from a local trace envelope."""
        if not isinstance(trace_file, str) or not trace_file.strip() or "\x00" in trace_file:
            return None, None
        raw_p = Path(trace_file.strip())
        candidates = [raw_p] if raw_p.is_absolute() else [self.root / raw_p, self.state / raw_p]
        env = None
        for cand in candidates:
            try:
                resolved = cand.resolve()
            except OSError:
                continue
            if not (resolved.is_relative_to(self.state) or resolved.is_relative_to(self.root)):
                continue
            if resolved.is_file():
                env = _read_json(resolved)
                if isinstance(env, dict):
                    break
                env = None
        if not isinstance(env, dict):
            return None, None
        ans_raw = (
            env.get("answer_raw")
            or env.get("response_text")
            or env.get("raw_response")
            or env.get("assistant_response")
            or env.get("final_text")
            or None
        )
        if not ans_raw and isinstance(env.get("steps"), list):
            for step in reversed(env["steps"]):
                if isinstance(step, dict) and str(step.get("role") or "assistant") == "assistant":
                    txt = step.get("content") or step.get("text")
                    if isinstance(txt, str) and txt.strip():
                        ans_raw = txt
                        break
        fstate = env.get("final_state") if isinstance(env.get("final_state"), dict) else {}
        judge_resp = (
            env.get("judge_response")
            or env.get("judge_text")
            or fstate.get("judge_response")
            or fstate.get("judge_text")
            or None
        )
        return (str(ans_raw) if ans_raw else None), (str(judge_resp) if judge_resp else None)

    def benchmark_tasks_browser(
        self,
        bid: str,
        *,
        bucket: str = "all",
        q: str = "",
        page: int = 1,
        page_size: int = 25,
    ) -> dict:
        """Paginated local task browser for ``GET /api/benchmarks/<id>/tasks-browser``."""
        bucket = bucket if bucket in (*BROWSER_BUCKETS, "failed") else "all"
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 200))
        entry_ids, materialized, records = self._build_browser_records(bid)

        bucket_counts = {b: 0 for b in BROWSER_BUCKETS}
        bucket_counts["all"] = len(records)
        failed_count = 0
        for rec in records:
            b = rec["bucket"]
            if b in bucket_counts:
                bucket_counts[b] += 1
            elif b == "failed":
                failed_count += 1
        if failed_count > 0:
            bucket_counts["failed"] = failed_count

        needle = q.strip().lower()
        filtered: list[dict] = []
        for rec in records:
            if bucket != "all" and rec["bucket"] != bucket:
                continue
            if needle:
                hay = f"{rec['task_id']} {rec.get('subtask') or ''} {rec.get('question_preview') or ''}".lower()
                if needle not in hay:
                    continue
            filtered.append(rec)

        total = len(filtered)
        total_pages = max(1, (total + page_size - 1) // page_size) if total else 0
        if total_pages > 0:
            page = min(page, total_pages)
        start = (page - 1) * page_size
        page_recs = filtered[start : start + page_size]

        rows_out = []
        for rec in page_recs:
            verdicts = []
            latest_by_model: dict[str, dict] = {}
            for jr in rec["journal_rows"]:
                model = feeds._public_model_label(jr.get("model_config_id") or jr.get("requested_model") or jr.get("model")) or "?"
                passed = jr.get("passed")
                st = str(jr.get("status") or ("passed" if passed is True else ("failed" if passed is False else "unscored")))
                lat = jr.get("latency_s")
                latest_by_model[model] = {
                    "model": model,
                    "passed": passed if isinstance(passed, bool) else None,
                    "status": st,
                    "latency_s": round(float(lat), 3) if isinstance(lat, (int, float)) else None,
                }
            verdicts = [latest_by_model[m] for m in sorted(latest_by_model)]
            rows_out.append({
                "task_id": rec["task_id"],
                "catalog_id": rec["catalog_id"],
                "bucket": rec["bucket"],
                "status": rec["status"],
                "is_sota_candidate": rec["is_sota_candidate"],
                "subtask": rec["subtask"],
                "question_preview": self._red(rec["question_preview"]),
                "modalities": rec["modalities"],
                "model_verdicts": verdicts,
                "has_reference": rec["has_reference"],
                "has_media": rec["has_media"],
            })

        return {
            "schema": "dynbench-console-tasks-browser/v1",
            "id": bid,
            "entry_ids": entry_ids,
            "materialized": materialized,
            "pull_cmd": f"dynbench data pull --select {' '.join(entry_ids)}" if entry_ids else None,
            "bucket": bucket,
            "q": q,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
            "bucket_counts": bucket_counts,
            "rows": rows_out,
        }

    def benchmark_task_detail(self, bid: str, task_id: str, *, catalog_id: str | None = None) -> dict:
        """Full local Q&A detail for ``GET /api/benchmarks/<id>/task/<task_id>`` (localhost only)."""
        if not task_id or "\x00" in task_id:
            raise LookupError("bad task id")
        if catalog_id is not None and not SAFE_NAME.match(catalog_id):
            raise LookupError("bad catalog id")
        entry_ids, materialized, records = self._build_browser_records(bid)
        if catalog_id:
            target = next((r for r in records if r["task_id"] == task_id and r["catalog_id"] == catalog_id), None)
        else:
            target = next((r for r in records if r["task_id"] == task_id), None)
        if target is None:
            raise LookupError(f"no task {task_id} in {bid}")

        raw_row = target["raw_row"] if isinstance(target["raw_row"], dict) else {}
        payload = raw_row.get("payload") if isinstance(raw_row.get("payload"), dict) else {}
        reference = raw_row.get("reference")
        rubric = payload.get("rubric") or (reference.get("rubric") if isinstance(reference, dict) else None)
        unit_tests = (
            payload.get("test")
            or payload.get("tests")
            or (reference.get("test") if isinstance(reference, dict) else None)
            or (reference.get("tests") if isinstance(reference, dict) else None)
            or (reference.get("unit_tests") if isinstance(reference, dict) else None)
        )

        responses: list[dict] = []
        for jr in target["journal_rows"]:
            model = feeds._public_model_label(jr.get("model_config_id") or jr.get("requested_model") or jr.get("model")) or "?"
            passed = jr.get("passed")
            st = str(jr.get("status") or ("passed" if passed is True else ("failed" if passed is False else "unscored")))
            ans_raw = jr.get("answer_raw") or jr.get("response_text") or jr.get("raw_response") or jr.get("answer_text")
            ans_ext = jr.get("answer_extracted")
            judge_resp = jr.get("judge_response") or jr.get("judge_text")
            if (ans_raw is None or judge_resp is None) and jr.get("trace_file"):
                fb_ans, fb_judge = self._read_trace_fallback(jr.get("trace_file"))
                if ans_raw is None and fb_ans is not None:
                    ans_raw = fb_ans
                if judge_resp is None and fb_judge is not None:
                    judge_resp = fb_judge
            grading = jr.get("grading")
            if grading is None:
                grading_keys = (
                    "grader_status", "grader_detail", "detail", "reason", "score",
                    "judge_status", "judge_latency_s", "rubric_satisfied", "rubric_verdicts",
                    "speedup", "correctness",
                )
                gdict = {k: jr[k] for k in grading_keys if k in jr and jr[k] is not None}
                grading = gdict or None
            lat = jr.get("latency_s")
            raw_attempt = jr.get("attempt")
            attempt_num = (int(raw_attempt) + 1) if isinstance(raw_attempt, int) and not isinstance(raw_attempt, bool) else 1
            responses.append({
                "run_id": jr.get("_run_id"),
                "model": model,
                "attempt": attempt_num,
                "passed": passed if isinstance(passed, bool) else None,
                "status": st,
                "latency_s": round(float(lat), 3) if isinstance(lat, (int, float)) else None,
                "answer_raw": self._red(str(ans_raw)) if ans_raw is not None else None,
                "answer_extracted": self._red(str(ans_ext)) if ans_ext is not None else None,
                "grading": _redact_obj(grading, self._red) if grading is not None else None,
                "judge_response": self._red(str(judge_resp)) if judge_resp is not None else None,
                "output_truncated": bool(jr.get("output_truncated") or jr.get("truncated")),
                "error": self._red(str(jr.get("error"))) if jr.get("error") else None,
                "timestamp": jr.get("timestamp") or jr.get("finished_at"),
            })

        sota_rec = target["sota_rec"]
        sota_info = (
            {
                "status": sota_rec.get("status"),
                "review_ref": sota_rec.get("review_ref"),
                "revision_hash": sota_rec.get("revision_hash"),
                "activated_at": sota_rec.get("activated_at") or sota_rec.get("entered_at"),
                "graduated_at": sota_rec.get("graduated_at"),
                "first_solver": feeds._public_model_label(sota_rec.get("first_solver")) or None,
            }
            if isinstance(sota_rec, dict)
            else None
        )

        return {
            "schema": "dynbench-console-task-detail/v1",
            "id": bid,
            "catalog_id": target["catalog_id"],
            "task_id": target["task_id"],
            "bucket": target["bucket"],
            "status": target["status"],
            "is_sota_candidate": target["is_sota_candidate"],
            "subtask": target["subtask"],
            "modalities": target["modalities"],
            "materialized": target["materialized"],
            "pull_cmd": f"dynbench data pull --select {' '.join(entry_ids)}" if entry_ids else None,
            "question": self._red(target["question"]) if target["question"] else None,
            "prompt_payload": _redact_obj(payload, self._red) if payload else None,
            "reference": _redact_obj(reference, self._red) if reference is not None else None,
            "rubric": _redact_obj(rubric, self._red) if rubric is not None else None,
            "unit_tests": _redact_obj(unit_tests, self._red) if unit_tests is not None else None,
            "media": target["media"],
            "sota_state": sota_info,
            "errata": target["errata_refs"],
            "model_responses": responses,
        }

    def benchmark_media(self, bid: str, rel_path: str, *, catalog_id: str | None = None) -> tuple[bytes, str]:
        """Serve a local media file strictly inside confined benchmark/asset roots with path-traversal protection."""
        bid, entry_ids, _, _ = self._resolve_benchmark_scope(bid)
        if not isinstance(rel_path, str) or not rel_path.strip():
            raise LookupError("missing media path")
        if "\x00" in rel_path or "\\" in rel_path:
            raise PermissionError("invalid media path")
        raw = rel_path.strip()
        if raw.startswith("/") or Path(raw).is_absolute() or ".." in Path(raw).parts or ".." in raw:
            raise PermissionError("path traversal rejected")
        while raw.startswith("./"):
            raw = raw[2:]
        if not raw or raw.startswith("/") or ".." in Path(raw).parts:
            raise PermissionError("path traversal rejected")
        ext = Path(raw).suffix.lower()
        if ext not in ALLOWED_MEDIA_EXTS:
            raise PermissionError(f"unsupported media file type: {ext or 'none'}")

        if catalog_id is not None:
            if not SAFE_NAME.match(catalog_id):
                raise PermissionError("invalid catalog id")
            if catalog_id != bid and catalog_id not in entry_ids:
                raise LookupError(f"catalog_id {catalog_id} not in {bid}")
            lookup_cids = [catalog_id]
        else:
            lookup_cids = [bid, *entry_ids]

        candidate_dirs = self._media_roots_for(lookup_cids)
        for bdir, confine_root in candidate_dirs:
            raw_target = bdir / raw
            resolved = raw_target.resolve()
            if not resolved.is_relative_to(bdir) or not resolved.is_relative_to(confine_root):
                raise PermissionError("path traversal rejected")
            if resolved.is_file():
                size = resolved.stat().st_size
                if size > MAX_MEDIA_BYTES:
                    raise ValueError(f"media file exceeds {MAX_MEDIA_BYTES // (1024 * 1024)} MB limit")
                mime = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
                return resolved.read_bytes(), mime
        raise LookupError(f"no media file {raw} for {bid}")

    def matrix_feed(self) -> dict:
        def build():
            bench = self.benchmarks("zh")
            return feeds.build_matrix(bench.get("status") or [], self.matrix(), generated_at=_iso(self.clock()) or "")

        return self._cached("matrix_feed", build)

    def _static_feed(self, name: str) -> dict | None:
        for base in (self.root / "site" / "dist" / "data", self.root / "site" / "public" / "data"):
            data = _read_json(base / name)
            if isinstance(data, dict):
                return data
        return None

    def leaderboard(self, lang: str = "zh") -> dict:
        lang = lang if lang in ("zh", "en") else "zh"

        def build():
            base = self._static_feed(f"leaderboard.{lang}.json") or {}
            plan = self.plan()
            stage_e = next((s for s in plan["stages"] if s.get("id") == "E"), None)
            history = _read_json(self.root / "results" / "history" / "summary.json") or {}
            official = history.get("official_sota_fail") or {}
            published = official.get("status") not in (None, "not_published") if official else bool(base.get("published"))
            load = self._loader(lang)
            inv = _read_json(self.root / "configs" / "inventory.json") or {}
            try:
                inv = load("configs/inventory.json")
            except (OSError, ValueError):
                pass

            releases = [
                r for r in (base.get("releases") or [
                    {"id": r.get("id"), "track": r.get("track"), "rule": _fmt_rule(r),
                     "page": r["page"]["slug"] if isinstance(r.get("page"), dict) else r.get("page")}
                    for r in (inv.get("pipeline") or {}).get("releases") or []
                    if r.get("scope") != "internal" and r.get("id") != "control"
                ])
                if r.get("id") != "control" and r.get("scope") != "internal"
            ]
            return {
                **base,
                "schema": feeds.LEADERBOARD_SCHEMA,
                "lang": lang,
                "generated_at": _iso(self.clock()),
                "published": published,
                "entries": base.get("entries") or [],
                "panel": (official.get("panel") or []) if official else (base.get("panel") or []),
                "target": (official.get("target_size") if official and official.get("target_size") is not None else (base.get("target") or 0)),
                "candidates": (history.get("common_failure_count") if history and history.get("common_failure_count") is not None else (base.get("candidates") or 0)),
                "releases": releases,
                "stage_e": [{"id": i["id"], "title": i["title"], "status": i["status"]}
                            for i in (stage_e.get("items") if stage_e else [])],
            }

        return self._cached(f"leaderboard:{lang}", build)

    def site_overview(self, lang: str = "zh") -> dict:
        lang = lang if lang in ("zh", "en") else "zh"

        def build():
            base = dict(self._static_feed(f"overview.{lang}.json") or {})
            bench = self.benchmarks(lang)
            plan = self.plan()
            ov = self.overview()
            status = bench.get("status") or []
            lifecycle = bench.get("lifecycle") or {"stages": {}, "items": [], "counts": {}}
            groups = bench.get("groups") or []
            funnel = bench.get("funnel") or []
            board_sum = feeds.build_board_summary(status, lifecycle, groups, funnel, plan["stages"])
            repo = ov.get("repo") or {}
            inv = {}
            try:
                inv = self._loader(lang)("configs/inventory.json")
            except (OSError, ValueError):
                pass
            tasks_total = sum(int(r.get("tasks") or 0) for r in status)
            counts = dict(base.get("counts") or {})
            counts.update({
                "catalog_entries": len(status),
                "certified": board_sum["certified"],
                "integrated": board_sum["families"],
                "tracked": board_sum["tracked"],
                "tasks_total": tasks_total,
            })
            compact_benchmarks = [
                {
                    "id": g.get("id"),
                    "title": g.get("title"),
                    "items": [
                        {
                            "id": b.get("id"),
                            "name": b.get("name"),
                            "status": b.get("status"),
                            "tier": b.get("tier"),
                            "priority": b.get("priority"),
                            "tasks": sum(
                                int(r.get("tasks") or 0)
                                for r in status
                                if r["benchmark_id"] in (b.get("catalog") or [])
                            ) or b.get("tasks") or 0,
                        }
                        for b in g.get("items") or []
                    ],
                }
                for g in groups
            ]
            history = _read_json(self.root / "results" / "history" / "summary.json") or {}
            official = history.get("official_sota_fail") or {}

            raw_releases = base.get("releases") or [
                {
                    "id": r.get("id"),
                    "track": r.get("track"),
                    "rule": _fmt_rule(r),
                    "frozen": r.get("frozen") is True,
                    "page": r["page"]["slug"] if isinstance(r.get("page"), dict) else r.get("page"),
                }
                for r in (inv.get("pipeline") or {}).get("releases") or []
            ]
            public_releases = [
                r for r in raw_releases
                if r.get("id") != "control" and r.get("scope") != "internal"
            ]
            internal_suites = base.get("internalSuites") or [
                {
                    "id": r.get("id"),
                    "track": r.get("track"),
                    "scope": "internal",
                    "rule": _fmt_rule(r),
                    "frozen": r.get("frozen") is True,
                    "page": r["page"]["slug"] if isinstance(r.get("page"), dict) else r.get("page"),
                }
                for r in (inv.get("pipeline") or {}).get("internal_suites") or []
            ]
            base.update({
                "schema": feeds.OVERVIEW_SCHEMA,
                "lang": lang,
                "generated_at": _iso(self.clock()),
                "repo": base.get("repo") or inv.get("repo") or "",
                "repo_info": {"url": base.get("repo") or inv.get("repo") or "", "branch": repo.get("branch"),
                              "head": repo.get("head"), "dirty": repo.get("dirty", False)},
                "counts": counts,
                "sections": base.get("sections") or inv.get("sections") or {"tracks": {"title": "", "summary": ""}, "goals": {"title": "", "summary": ""}},
                "releases": public_releases,
                "internalSuites": internal_suites,
                "controls": base.get("controls") or {"ok": 0, "total": 0},
                "goals": base.get("goals") or [],
                "board": board_sum,
                "stages": lifecycle.get("stages") or base.get("stages") or {},
                "benchmarks": compact_benchmarks or base.get("benchmarks") or [],
                "hooks": feeds.build_hooks_catalog(
                    bench.get("entries"),
                    _read_json(self.root / "configs" / "capabilities.json") or {},
                    lang,
                    inv_groups=groups,
                ),
                "activity": ov.get("activity") or base.get("activity") or [],
            })
            if official:
                base["sotaFail"] = {
                    "target": official.get("target_size", 0),
                    "actual": official.get("actual_size", 0),
                    "published": official.get("status") not in (None, "not_published"),
                }
            if "common_failure_count" in history:
                base["candidates"] = history["common_failure_count"]
            if "evolution_events" in history:
                base["evolvingEvents"] = len(history["evolution_events"]) if isinstance(history["evolution_events"], list) else history["evolution_events"]
            return base

        return self._cached(f"site_overview:{lang}", build)

    def manifest(self) -> dict:
        def build():
            idx = self.benchmarks_index("zh")
            repo = self.repo()
            inv = _read_json(self.root / "configs" / "inventory.json") or {}
            counts = idx.get("counts") or {}
            sota = self.public_sota()
            details = self._benchmark_details() if sota.get("published") else {}
            engineerings = self._benchmark_detail_bundles()[2] if sota.get("published") else {}
            tasks_index = [
                bid
                for bid, d in details.items()
                if d.get("stage") == "onboarded"
                and (
                    ((engineerings.get(bid) or {}).get("evolution") or {}).get("tasks_file")
                    or (d.get("evolution") or {}).get("tasks_file")
                )
            ]
            return feeds.build_manifest(
                generated_at=_iso(self.clock()) or "",
                mode="live",
                repo_info={"url": inv.get("repo") or "", "branch": repo.get("branch"), "head": repo.get("head"),
                           "dirty": repo.get("dirty", False)},
                counts={
                    "benchmarks": counts.get("total", 0),
                    "onboarded": counts.get("onboarded", 0),
                    "catalog_entries": counts.get("catalog_entries", 0),
                    "certified": counts.get("certified", 0),
                    "tasks_total": counts.get("tasks_total", 0),
                    "stages": {f["stage"]: f["count"] for f in idx.get("funnel") or []},
                    "lifecycle": feeds.pipeline_lifecycle_counts(self.pipeline()),
                    "sota_published": bool(sota.get("published")),
                },
                files={
                    "overview.zh": {"path": "/api/site/overview?lang=zh"},
                    "overview.en": {"path": "/api/site/overview?lang=en"},
                    "benchmarks-index.zh": {"path": "/api/benchmarks/index?lang=zh"},
                    "benchmarks-index.en": {"path": "/api/benchmarks/index?lang=en"},
                    "matrix": {"path": "/api/matrix"},
                    "leaderboard.zh": {"path": "/api/leaderboard?lang=zh"},
                    "leaderboard.en": {"path": "/api/leaderboard?lang=en"},
                    "plan": {"path": "/api/plan"},
                    "pipeline": {"path": "/api/pipeline"},
                    "sota-fail": {"path": "/api/sota-fail/index"},
                },
                benchmarks_version="live",
                tasks_index=tasks_index,
            )

        return self._cached("manifest", build)

    def matrix(self) -> dict:
        """benchmark × model pass counts over every run journal (scored rows only count toward the rate)."""
        cells: dict[tuple, dict] = {}
        for run in self.runs()["runs"]:
            for cell in run["cells"]:
                key = (cell["benchmark"], cell["model"])
                into = cells.setdefault(key, {"benchmark": cell["benchmark"], "model": cell["model"], "passed": 0,
                                              "failed": 0, "unscored": 0, "runs": 0})
                for k in ("passed", "failed", "unscored"):
                    into[k] += cell[k]
                into["runs"] += 1
        return {"models": sorted({k[1] for k in cells}), "benchmarks": sorted({k[0] for k in cells}),
                "cells": sorted(cells.values(), key=lambda c: (c["benchmark"], c["model"]))}

    # ---- dispatch
    def dispatch(self) -> dict:
        return self._cached("dispatch", self._dispatch)

    def _dispatch(self) -> dict:
        folder = self.state / "dispatch"
        waves, rounds = [], []
        for path in sorted(p for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []:
            if not SAFE_NAME.match(path.name):
                continue
            meta = _read_json(path / "wave.json")
            if isinstance(meta, dict):
                waves.append(self._wave(path, meta))
            elif any(path.glob("*.md")):  # an older round; folders without Markdown (briefs/) are not rounds
                rounds.append(self._round(path))
        waves.sort(key=lambda w: (w.get("created_at") or "", w["wave"]), reverse=True)
        rounds.sort(key=lambda r: [int(n) if n.isdigit() else n for n in re.split(r"(\d+)", r["id"])], reverse=True)
        counts = {s: 0 for s in WORKER_STATES}
        for wave in waves:
            for worker in wave["workers"]:
                counts[worker["state"]] = counts.get(worker["state"], 0) + 1
        return {"waves": waves, "rounds": rounds, "counts": counts, "states": list(WORKER_STATES)}

    def _wave(self, path: Path, meta: dict) -> dict:
        now = self.clock()
        listed = [w for w in meta.get("workers") or [] if isinstance(w, str)]
        listed += [w for w in meta.get("kind_workers") or [] if isinstance(w, str) and w not in listed]
        listed += [w for w in meta.get("research_workers") or [] if isinstance(w, str) and w not in listed]
        found = [p.name for p in sorted(path.iterdir()) if p.is_dir() and SAFE_NAME.match(p.name)]
        workers = []
        for wid in list(dict.fromkeys(listed + found)):
            workers.append(self._worker(path / wid, wid, meta, now))
        order = {s: i for i, s in enumerate(("running", "certifying", "queued", "blocked", "failed", "done"))}
        workers.sort(key=lambda w: (order.get(w["state"], 9), w["id"]))
        keep = ("schema", "created_at", "agent", "agent_version", "model", "concurrency", "base")
        started = [w for w in workers if w["started_at"]]
        totals = {"workers": len(workers), "started": len(started),
                  "sessions": sum((w["continues"] or 0) + 1 for w in started),
                  "continues": sum(w["continues"] or 0 for w in workers),
                  "turns": sum(w["turns"] or 0 for w in workers), "tool_calls": sum(w["tool_calls"] or 0 for w in workers),
                  "elapsed_s": sum(w["elapsed_s"] or 0 for w in workers),
                  "commits": sum(len(w["commits"]) for w in workers)}
        return {"wave": meta.get("wave") or path.name, "dir": path.name, **{k: meta.get(k) for k in keep},
                "workers": workers, "totals": totals, "harvest": self._harvest(path),
                "counts": {s: sum(1 for w in workers if w["state"] == s) for s in {w["state"] for w in workers}}}

    def _worker(self, path: Path, wid: str, meta: dict, now: float) -> dict:
        raw = _read_json(path / "status.json")
        status = raw if isinstance(raw, dict) else {}
        state = status.get("state") if isinstance(status.get("state"), str) else ("queued" if not raw else "unknown")
        started, finished = _parse_time(status.get("started_at")), _parse_time(status.get("finished_at"))
        updated = _parse_time(status.get("updated_at")) or _mtime(path / "status.json")
        log_name = status.get("log") if isinstance(status.get("log"), str) and SAFE_NAME.match(status["log"]) \
            else "codex.jsonl"
        log = path / log_name
        turns, tool_calls, summary = status.get("turns"), status.get("tool_calls"), status.get("summary")
        if log.is_file() and (turns is None or tool_calls is None or not summary):
            scanned = self._by_file(log, scan_log)
            turns = scanned["turns"] if turns is None else turns
            tool_calls = scanned["tool_calls"] if tool_calls is None else tool_calls
            summary = summary or scanned["last_message"]
        if not summary and (path / "last_message.md").is_file():
            summary = (path / "last_message.md").read_text(encoding="utf-8", errors="replace")
        live = state in ("running", "certifying")
        report_name = status.get("report") if isinstance(status.get("report"), str) and SAFE_NAME.match(status["report"]) \
            else "report.md"
        certify = status.get("certify") if isinstance(status.get("certify"), dict) else {}
        gate = status.get("gate") if isinstance(status.get("gate"), dict) else {}
        commits = [{"sha": str(c.get("sha", ""))[:10], "subject": self._red(str(c.get("subject", "")))}
                   for c in status.get("commits") or [] if isinstance(c, dict)]
        return {
            "id": wid, "kind": status.get("kind") or ("shared-kind" if wid in (meta.get("kind_workers") or []) else "benchmark"),
            "benchmark": status.get("benchmark") or (wid if wid not in (meta.get("kind_workers") or []) else None),
            "final_id": status.get("final_id"), "branch": status.get("branch"),
            "agent": status.get("agent") or meta.get("agent"), "model": status.get("model") or meta.get("model"),
            "state": state, "started_at": status.get("started_at"), "updated_at": _iso(updated) if updated else None,
            "finished_at": status.get("finished_at"), "exit_code": status.get("exit_code"),
            "elapsed_s": round(((finished or (now if live else updated) or now) - started)) if started else None,
            "stale": bool(live and updated and now - updated > STALE_WORKER),
            "turns": turns, "tool_calls": tool_calls, "commits": commits,
            "certify": {"result": certify.get("result"), "at": certify.get("at")},
            "gate": {"result": gate.get("result")},
            "requests": status.get("requests") if isinstance(status.get("requests"), dict) else {},
            "summary": self._red(_clip(summary or "", SUMMARY_LIMIT)),
            "blocked_on": self._red(status.get("blocked_on") or "") or None,
            "has_log": log.is_file(), "log_bytes": log.stat().st_size if log.is_file() else 0,
            "has_report": (path / report_name).is_file() or (path / "last_message.md").is_file(),
            # Fresh Codex sessions after the first one (the dispatcher continues a worker with a recap).
            "continues": status.get("continues") if isinstance(status.get("continues"), int) else None,
            "errors": [self._red(_clip(str(e), 300)) for e in status.get("errors") or []][-3:]
            if isinstance(status.get("errors"), list) else [],
            "alive": _pid_alive(status["pid"]) if live and status.get("pid") else None,
            "has_notes": (path / "worker-notes.md").is_file(),
            "harvested": self._harvested(status.get("harvested")),
        }

    def _harvested(self, value) -> dict | None:
        """``harvested: {at, action, log}`` written by the dispatcher's harvest step, redacted."""
        if not isinstance(value, dict):
            return None
        return {"at": value.get("at"), "action": self._red(str(value.get("action") or "")),
                "log": [self._red(str(x)) for x in value.get("log") or [] if isinstance(x, (str, int, float))]}

    def _harvest(self, path: Path) -> dict | None:
        """``harvest.json`` of a wave ({at, applied, rows: [{id, state, action, log, help_needed}]}), redacted."""
        data = _read_json(path / "harvest.json")
        if not isinstance(data, dict):
            return {"at": None, "applied": None, "rows": [], "markdown_only": True} if (path / "harvest.md").is_file() else None
        rows = []
        for row in data.get("rows") or []:
            if not isinstance(row, dict):
                continue
            listed = lambda key: [self._red(str(x)) for x in row.get(key) or [] if isinstance(x, (str, int, float))]  # noqa: E731
            rows.append({"id": str(row.get("id", "")), "state": row.get("state"), "action": self._red(str(row.get("action") or "")),
                         "log": listed("log"), "help_needed": listed("help_needed")})
        return {"at": data.get("at"), "applied": data.get("applied"), "rows": rows, "has_markdown": (path / "harvest.md").is_file()}

    def _round(self, path: Path) -> dict:
        files = sorted(p.stem for p in path.glob("*.md") if p.stem not in ("summary", "README") and SAFE_NAME.match(p.stem))
        summary = path / "summary.md"
        readme = path / "README.md"
        text = summary.read_text(encoding="utf-8", errors="replace") if summary.is_file() else ""
        title = next((l.lstrip("# ").strip() for l in text.splitlines() if l.startswith("#")), path.name)
        return {"id": path.name, "title": self._red(title), "summary": self._red(_clip(text, MARKDOWN_LIMIT)),
                "readme": self._red(_clip(readme.read_text(encoding="utf-8", errors="replace"), 4000)) if readme.is_file() else "",
                "files": files, "updated_at": _iso(max(filter(None, [_mtime(p) for p in path.glob("*.md")]), default=None))}

    def worker_log(self, wave: str, worker: str, tail: int = 200) -> dict:
        if not (SAFE_NAME.match(wave) and SAFE_NAME.match(worker)):
            raise LookupError("bad name")
        dispatch_root = (self.state / "dispatch").resolve()
        folder = (self.state / "dispatch" / wave / worker).resolve()
        if not folder.is_relative_to(dispatch_root) or not folder.is_dir():
            raise LookupError(f"no worker {wave}/{worker}")
        status = _read_json(folder / "status.json") or {}
        name = status.get("log") if isinstance(status.get("log"), str) and SAFE_NAME.match(status.get("log", "")) else "codex.jsonl"
        log = (folder / name).resolve()
        if not log.is_relative_to(dispatch_root):
            raise LookupError("bad log path")
        tail = max(1, min(int(tail), 2000))
        events = []
        for line in tail_lines(log, tail):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                described = describe_event(event) if isinstance(event, dict) else {"type": "raw", "kind": None, "text": line}
            except ValueError:
                described = {"type": "raw", "kind": None, "text": _clip(line, 4000)}
            described["text"] = self._red(described["text"])
            events.append(described)
        return {"wave": wave, "worker": worker, "log": name, "exists": log.is_file(),
                "bytes": log.stat().st_size if log.is_file() else 0, "updated_at": _iso(_mtime(log)), "events": events}

    def notes(self, wave: str, worker: str) -> dict:
        """The worker's ``worker-notes.md`` (the dispatcher copies it from the worktree), redacted."""
        if not (SAFE_NAME.match(wave) and SAFE_NAME.match(worker)):
            raise LookupError("bad name")
        dispatch_root = (self.state / "dispatch").resolve()
        path = (self.state / "dispatch" / wave / worker / "worker-notes.md").resolve()
        if not path.is_relative_to(dispatch_root) or not path.is_file():
            raise LookupError(f"no notes for {wave}/{worker}")
        text = path.read_text(encoding="utf-8", errors="replace")
        return {"wave": wave, "worker": worker, "updated_at": _iso(_mtime(path)), "markdown": self._red(_clip(text, MARKDOWN_LIMIT))}

    def report(self, wave: str, name: str) -> dict:
        if not (SAFE_NAME.match(wave) and SAFE_NAME.match(name)):
            raise LookupError("bad name")
        dispatch_root = (self.state / "dispatch").resolve()
        folder = (self.state / "dispatch" / wave).resolve()
        if not folder.is_relative_to(dispatch_root):
            raise LookupError("bad wave path")
        candidates = [folder / name / "report.md", folder / name / "last_message.md", folder / f"{name}.md"]
        if name == "harvest":
            candidates.insert(0, folder / "harvest.md")
        status = _read_json(folder / name / "status.json") or {}
        if isinstance(status.get("report"), str) and SAFE_NAME.match(status["report"]):
            candidates.insert(0, folder / name / status["report"])
        for path in candidates:
            resolved = path.resolve()
            if resolved.is_relative_to(dispatch_root) and resolved.is_file():
                text = resolved.read_text(encoding="utf-8", errors="replace")
                return {"wave": wave, "name": name, "file": path.name, "markdown": self._red(_clip(text, MARKDOWN_LIMIT))}
        raise LookupError(f"no report for {wave}/{name}")

    # ---- runs
    def runs(self) -> dict:
        return self._cached("runs", self._runs)

    def _runs(self) -> dict:
        now = self.clock()
        runs = []
        service = self.state / "service-runs"
        for folder in sorted(p for p in service.iterdir() if p.is_dir()) if service.is_dir() else []:
            runs.append(self._run(folder.name, "service", folder / "journal.jsonl", folder, now))
        journals = self.state / "journals"
        for path in sorted(journals.glob("*.jsonl")) if journals.is_dir() else []:
            runs.append(self._run(path.stem, "journal", path, None, now))
        runs.sort(key=lambda r: (not r["running"], -(r["_updated"] or 0)))
        for run in runs:
            run.pop("_updated")
        return {"runs": runs, "running": sum(r["running"] for r in runs)}

    def _run(self, run_id: str, source: str, journal: Path, folder: Path | None, now: float) -> dict:
        stats = self._by_file(journal, journal_stats) if journal.is_file() else journal_stats(None)
        request = _read_json(folder / "request.json") if folder else None
        report = folder / "report.json" if folder else None
        log = folder / "log.txt" if folder else None
        pid = (folder / "pid").read_text().strip() if folder and (folder / "pid").is_file() else None
        times = [t for t in (_mtime(journal), _mtime(log) if log else None, _mtime(report) if report else None) if t]
        updated = max(times) if times else None
        starts = [t for t in (_mtime(folder / "request.json") if folder else None, stats["first_seen"]) if t]
        planned = None
        if isinstance(request, dict):
            try:
                planned = int(request.get("limit") or 0) * len(request.get("benchmarks") or []) * len(request.get("models") or [])
                planned *= int(request.get("attempts") or 1)
            except (TypeError, ValueError):
                planned = None
        finished = bool(report and report.is_file())
        running = not finished and (_pid_alive(pid) if pid else bool(updated and now - updated < RUNNING_WINDOW))
        if finished:
            state = "finished"
        elif running:
            state = "running"
        elif log and log.is_file() and "Traceback" in "\n".join(tail_lines(log, 40)):
            state = "failed"
        else:
            state = "stopped"
        return {"id": run_id, "source": source, "state": state, "running": running, "planned": planned or None,
                "rows": stats["rows"], "passed": stats["passed"], "failed": stats["failed"], "unscored": stats["unscored"],
                "cache_hits": stats["cache_hits"], "benchmarks": stats["benchmarks"], "models": stats["models"],
                "cells": stats["cells"], "started_at": _iso(min(starts)) if starts else None, "updated_at": _iso(updated),
                "request": {k: request.get(k) for k in ("benchmarks", "models", "limit", "jobs", "cache")}
                if isinstance(request, dict) else None, "_updated": updated}

    # ---- plan
    def plan(self) -> dict:
        def build():
            plan_path = self.root / "docs" / "roadmap" / "product_plan.md"
            status_path = self.root / "docs" / "roadmap" / "implementation_status.md"
            plan = board.parse_plan(plan_path.read_text(encoding="utf-8")) if plan_path.is_file() else {"stages": []}
            for stage in plan["stages"]:
                for item in stage["items"]:
                    for key in ("title", "note", "acceptance"):
                        item[key] = self._red(item[key])
            checklist = board.checklist(status_path.read_text(encoding="utf-8")) if status_path.is_file() \
                else {"sections": [], "done": 0, "todo": 0}
            return {"schema": feeds.PLAN_SCHEMA, "generated_at": _iso(self.clock()), **plan, "checklist": checklist}
        return self._cached("plan", build)

    # ---- overview
    def overview(self) -> dict:
        return self._cached("overview", self._overview)

    def _overview(self) -> dict:
        bench, dispatch, runs, plan, repo = self.benchmarks(), self.dispatch(), self.runs(), self.plan(), self.repo()
        items = [i for s in plan["stages"] for i in s["items"]]
        status = bench.get("status") or []
        lifecycle = bench.get("lifecycle") or {"items": [], "counts": {}}
        queue: dict[str, int] = {}
        for item in lifecycle["items"]:
            key = item["dispatch"].split(":")[0]
            queue[key] = queue.get(key, 0) + 1
        workers = [w for wave in dispatch["waves"] for w in wave["workers"]]
        counts = {
            "tracked": len(lifecycle["items"]) + sum(1 for g in bench.get("groups", []) for i in g["items"]
                                                     if i.get("status") == "integrated"),
            "catalog_entries": len(status),
            "certified": sum(1 for r in status if r["state"] == "certified"),
            "levels": {str(level): sum(1 for r in status if r["level"] == level) for level in range(5)},
            "coverage": {c: sum(1 for r in status if r["coverage"] == c) for c in ("none", "partial", "full")},
            "queue": queue,
            "workers": {s: sum(1 for w in workers if w["state"] == s) for s in {w["state"] for w in workers}},
            "workers_total": len(workers), "waves": len(dispatch["waves"]), "rounds": len(dispatch["rounds"]),
            "runs": len(runs["runs"]), "runs_running": runs["running"],
            "rows": sum(r["rows"] for r in runs["runs"]),
            "plan": {s: sum(1 for i in items if i["status"] == s) for s in ("done", "usable", "partial", "todo", "skipped")},
            "plan_total": len(items), "checklist": {"done": plan["checklist"]["done"], "todo": plan["checklist"]["todo"]},
        }
        return {"generated_at": _iso(self.clock()), "repo": repo, "counts": counts, "funnel": bench.get("funnel") or [],
                "activity": self._activity(repo, status, dispatch, runs), "error": bench.get("error"),
                "state_dir": bool(self.state.is_dir())}

    def _activity(self, repo: dict, status: list[dict], dispatch: dict, runs: dict) -> list[dict]:
        events = [{"at": c["date"], "type": "commit", "title": c["subject"], "ref": c["sha"]} for c in repo["commits"]]
        events += [{"at": r["certified_at"], "type": "certify", "title": r["benchmark_id"], "ref": r["state"]}
                   for r in status if r.get("certified_at")]
        for wave in dispatch["waves"]:
            for w in wave["workers"]:
                if w.get("finished_at"):
                    events.append({"at": w["finished_at"], "type": "worker", "title": f"{wave['wave']} · {w['id']}", "ref": w["state"]})
                if w.get("started_at"):
                    events.append({"at": w["started_at"], "type": "worker", "title": f"{wave['wave']} · {w['id']}", "ref": "started"})
        for run in runs["runs"]:
            if run.get("updated_at"):
                events.append({"at": run["updated_at"], "type": "run", "title": run["id"], "ref": run["state"]})
        keyed = [(t, e) for e in events if (t := _parse_time(e["at"]))]
        keyed.sort(key=lambda pair: pair[0], reverse=True)
        return [{**e, "at": _iso(t)} for t, e in keyed[:40]]

    # ---- routing
    def route(self, path: str, query: dict) -> tuple[int, object]:
        parts = [unquote(p) for p in path.strip("/").split("/")][1:]  # drop "api"
        first = lambda key, default: (query.get(key) or [default])[0]  # noqa: E731
        try:
            if parts == ["manifest"]:
                return 200, self.manifest()
            if parts == ["overview"]:
                return 200, self.overview()
            if parts == ["site", "overview"]:
                return 200, self.site_overview(first("lang", "zh"))
            if parts == ["benchmarks"]:
                return 200, self.benchmarks(first("lang", "zh"))
            if parts == ["benchmarks", "index"]:
                return 200, self.benchmarks_index(first("lang", "zh"))
            if parts == ["pipeline"]:
                return 200, self.pipeline()
            if parts == ["sota-fail", "index"]:
                return 200, self.sota_fail_index()
            if len(parts) == 2 and parts[0] == "benchmarks":
                return 200, self.benchmark_detail(parts[1])
            if len(parts) == 3 and parts[0] == "benchmarks" and parts[2] == "protocol":
                return 200, self.benchmark_protocol(parts[1])
            if len(parts) == 3 and parts[0] == "benchmarks" and parts[2] == "engineering":
                return 200, self.benchmark_engineering(parts[1])
            if len(parts) == 3 and parts[0] == "benchmarks" and parts[2] == "tasks":
                try:
                    shard = int(first("shard", "0"))
                except ValueError:
                    shard = 0
                return 200, self.benchmark_tasks(parts[1], shard=shard)
            if len(parts) == 3 and parts[0] == "benchmarks" and parts[2] == "tasks-browser":
                try:
                    page = int(first("page", "1"))
                except ValueError:
                    page = 1
                try:
                    page_size = int(first("page_size", "25"))
                except ValueError:
                    page_size = 25
                return 200, self.benchmark_tasks_browser(
                    parts[1],
                    bucket=first("bucket", "all"),
                    q=first("q", ""),
                    page=page,
                    page_size=page_size,
                )
            if len(parts) >= 4 and parts[0] == "benchmarks" and parts[2] == "task":
                task_id = "/".join(parts[3:])
                cid_param = first("catalog_id", "") or None
                return 200, self.benchmark_task_detail(parts[1], task_id, catalog_id=cid_param)
            if parts == ["matrix"]:
                return 200, self.matrix_feed()
            if parts == ["leaderboard"]:
                return 200, self.leaderboard(first("lang", "zh"))
            if parts == ["dispatch"]:
                return 200, self.dispatch()
            if len(parts) == 4 and parts[0] == "dispatch" and parts[3] == "log":
                try:
                    tail = int(first("tail", "200"))
                except ValueError:
                    tail = 200
                return 200, self.worker_log(parts[1], parts[2], tail)
            if len(parts) == 4 and parts[0] == "dispatch" and parts[3] == "notes":
                return 200, self.notes(parts[1], parts[2])
            if len(parts) == 4 and parts[0] == "dispatch" and parts[3] == "report":
                return 200, self.report(parts[1], parts[2])
            if parts == ["runs"]:
                return 200, self.runs()
            if parts == ["plan"]:
                return 200, self.plan()
            if parts in ([], [""]):
                return 200, {"endpoints": [
                    "/api/manifest", "/api/overview", "/api/site/overview?lang=zh|en",
                    "/api/benchmarks?lang=zh|en", "/api/benchmarks/index?lang=zh|en", "/api/benchmarks/<id>",
                    "/api/benchmarks/<id>/protocol", "/api/benchmarks/<id>/engineering",
                    "/api/benchmarks/<id>/tasks",
                    "/api/benchmarks/<id>/tasks-browser?bucket=all&q=&page=1&page_size=25",
                    "/api/benchmarks/<id>/task/<task_id>",
                    "/api/benchmarks/<id>/media?path=...",
                    "/api/sota-fail/index",
                    "/api/pipeline", "/api/matrix", "/api/leaderboard?lang=zh|en",
                    "/api/dispatch", "/api/dispatch/<wave>/<worker>/log?tail=200",
                    "/api/dispatch/<wave>/<name>/report", "/api/dispatch/<wave>/<worker>/notes",
                    "/api/runs", "/api/plan",
                ]}
        except LookupError as error:
            return 404, {"error": str(error)}
        return 404, {"error": f"unknown endpoint /{path.strip('/')}"}


def _load_jsonl_rows(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except OSError:
        return []
    return out


def _index_journal_by_benchmark(path: Path) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for row in _load_jsonl_rows(path):
        bid = row.get("benchmark_id")
        if not bid or not isinstance(bid, str):
            continue
        grouped.setdefault(bid, []).append(row)
    return grouped


def _extract_question_text(row: dict) -> str:
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else row
    for key in ("question", "prompt", "instruction", "problem", "task", "query", "text", "input"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val
    msgs = payload.get("messages")
    if isinstance(msgs, list) and msgs:
        parts = []
        for m in msgs:
            if isinstance(m, dict):
                role = m.get("role") or "user"
                content = m.get("content")
                if isinstance(content, str):
                    parts.append(f"[{role}] {content}")
                elif isinstance(content, list):
                    texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("text")]
                    if texts:
                        parts.append(f"[{role}] " + " ".join(texts))
        if parts:
            return "\n".join(parts)
    if isinstance(payload, dict) and payload:
        return json.dumps(payload, ensure_ascii=False)[:1000]
    return ""


def _extract_subtask(row: dict) -> str | None:
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    for src in (row, payload):
        for key in ("subtask", "category", "domain", "subject", "task_type", "split"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _redact_obj(obj, red_fn):
    if isinstance(obj, str):
        return red_fn(obj)
    if isinstance(obj, list):
        return [_redact_obj(v, red_fn) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_obj(v, red_fn) for k, v in obj.items()}
    return obj


def journal_stats(path: Path | None) -> dict:
    """Counts over one run journal: rows, passed / failed / unscored (passed: null), cache hits, and per
    benchmark × model cells."""
    out = {"rows": 0, "passed": 0, "failed": 0, "unscored": 0, "cache_hits": 0, "benchmarks": [], "models": [],
           "cells": [], "first_seen": None}
    if path is None:
        return out
    cells: dict[tuple, dict] = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or "benchmark_id" not in row:
                    continue
                key = (str(row.get("benchmark_id")), str(row.get("model_config_id") or row.get("requested_model") or "?"))
                cell = cells.setdefault(key, {"benchmark": key[0], "model": key[1], "rows": 0, "passed": 0, "failed": 0,
                                              "unscored": 0, "cache_hits": 0})
                verdict = "passed" if row.get("passed") is True else "failed" if row.get("passed") is False else "unscored"
                for target in (out, cell):
                    target["rows"] += 1
                    target[verdict] += 1
                    target["cache_hits"] += bool(row.get("cache_hit"))
        out["first_seen"] = path.stat().st_mtime
    except OSError:
        return out
    out["cells"] = sorted(cells.values(), key=lambda c: (c["benchmark"], c["model"]))
    out["benchmarks"] = sorted({k[0] for k in cells})
    out["models"] = sorted({k[1] for k in cells})
    return out


# --- HTTP ----------------------------------------------------------------------------------------------------

FALLBACK = """<!doctype html><meta charset="utf-8"><title>DynBench console</title>
<body style="font:15px/1.6 system-ui;margin:3rem auto;max-width:40rem">
<h1>DynBench console</h1><p>The site is not built (<code>site/dist</code> is missing), so only the JSON API is
available. Build it with <code>cd site &amp;&amp; npm ci &amp;&amp; npm run build</code>, or run
<code>dynbench console</code> without <code>--no-build</code>.</p>
<ul><li><a href="/api/overview">/api/overview</a></li><li><a href="/api/benchmarks">/api/benchmarks</a></li>
<li><a href="/api/dispatch">/api/dispatch</a></li><li><a href="/api/runs">/api/runs</a></li>
<li><a href="/api/plan">/api/plan</a></li></ul></body>"""


def _etag_for(payload: object) -> str:
    """Stable content ETag for a JSON payload, ignoring volatile top-level ``generated_at``."""
    stable = {k: v for k, v in payload.items() if k != "generated_at"} if isinstance(payload, dict) else payload
    raw = json.dumps(stable, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return f'"{hashlib.sha256(raw).hexdigest()[:16]}"'


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    target = etag.removeprefix("W/").strip()
    for part in header.split(","):
        token = part.strip()
        if token == "*" or token.removeprefix("W/").strip() == target:
            return True
    return False


def make_handler(console: Console, dist: Path, *, initial_task: str | None = None):
    dist = dist.resolve()
    default_redirect = (
        BASE + "sota-fail/?task=" + quote(initial_task, safe="")
        if initial_task
        else BASE + "console/"
    )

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
                    except PermissionError as error:
                        body = json.dumps({"error": console._red(str(error))}, ensure_ascii=False).encode("utf-8")
                        return self._send(403, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"})
                    except ValueError as error:
                        body = json.dumps({"error": console._red(str(error))}, ensure_ascii=False).encode("utf-8")
                        return self._send(413, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"})
                    except LookupError as error:
                        body = json.dumps({"error": console._red(str(error))}, ensure_ascii=False).encode("utf-8")
                        return self._send(404, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"})
                    except Exception as error:
                        body = json.dumps({"error": console._red(f"{type(error).__name__}: {error}")}, ensure_ascii=False).encode("utf-8")
                        return self._send(500, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"})
                try:
                    code, payload = console.route(url.path, query)
                except Exception as error:  # keep serving; report the error as JSON
                    code, payload = 500, {"error": console._red(f"{type(error).__name__}: {error}")}
                if code == 200:
                    etag = _etag_for(payload)
                    headers = {"Cache-Control": "no-cache", "ETag": etag}
                    if _etag_matches(self.headers.get("If-None-Match"), etag):
                        return self._send(304, b"", "application/json; charset=utf-8", headers)
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    return self._send(200, body, "application/json; charset=utf-8", headers)
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                return self._send(code, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"})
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


def serve(console: Console, host: str = "127.0.0.1", port: int = 4330, dist: Path | None = None,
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
