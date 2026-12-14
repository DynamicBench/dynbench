"""Shared constants, redaction, file/time helpers, and Codex/journal log parsers for ``dynbench console``."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from ..core import privacy as privacy_lib

BASE = "/dynbench/"
RUNNING_WINDOW = 120  # a journal or log written in the last two minutes counts as a live run
STALE_WORKER = 600  # a running worker whose status has not changed for ten minutes is flagged
WORKER_STATES = ("queued", "running", "certifying", "done", "failed", "blocked")
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SUMMARY_LIMIT = 2000
MARKDOWN_LIMIT = 60_000
BROWSER_BUCKETS = ("all", "solved", "blocked", "capability", "defect", "untested")
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
AUDIO_EXTS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".m4a"})
VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov"})
ALLOWED_MEDIA_EXTS = IMAGE_EXTS | AUDIO_EXTS | VIDEO_EXTS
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


def _redact_obj(obj, red_fn):
    if isinstance(obj, str):
        return red_fn(obj)
    if isinstance(obj, list):
        return [_redact_obj(v, red_fn) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_obj(v, red_fn) for k, v in obj.items()}
    return obj


# --- Small file & time helpers -------------------------------------------------------------------------------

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


# --- JSONL, task text & journal statistics -------------------------------------------------------------------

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
