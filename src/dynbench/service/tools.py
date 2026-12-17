"""The operations ``dynbench serve`` exposes, shared by the MCP server and the HTTP API.

Each tool takes and returns JSON-able values. Keys are never accepted as arguments: tools take
the *name* of an environment variable (``key_env``) that the server process can read.
Runs are started as ``dynbench bench run`` subprocesses with a journal, so the server returns
at once and ``run_status`` reads progress from the journal.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import urllib.parse
from pathlib import Path

from ..core.resources import data_root
from ..setup import catalog_view, scan

MAX_TASKS_PER_RUN = 200
MAX_EXIT_CODES = 512
_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/=-]{0,200}\Z")
_SAFE_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_SAFE_KEY_ENV = re.compile(r"[A-Z][A-Z0-9_]{1,127}\Z")


def _check(values, what):
    for value in values:
        if not isinstance(value, str) or not _SAFE.fullmatch(value):
            raise ValueError(f"invalid {what}: {value!r}")


def _check_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _SAFE_RUN_ID.fullmatch(run_id) or ".." in run_id:
        raise ValueError(f"invalid run_id: {run_id!r}")
    return run_id


def _check_scan_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return url
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return url
    raise ValueError("scan_models url must use https:// (or http:// on loopback)")


class Tools:
    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.runs_dir = self.state_dir / "service-runs"
        self._procs: dict[str, subprocess.Popen] = {}
        self._exit_codes: dict[str, int] = {}
        self._lock = threading.Lock()

    # ---- catalog and setup
    def search_benchmarks(self, query: str = "") -> list[dict]:
        return catalog_view.search(data_root(), query)

    def scan_models(self, url: str, key_env: str, models: list[str] | None = None,
                    probes: list[str] | None = None) -> dict:
        _check_scan_url(url)
        if not isinstance(key_env, str) or not _SAFE_KEY_ENV.fullmatch(key_env):
            raise ValueError(f"invalid key_env: {key_env!r}")
        key = os.environ.get(key_env)
        if not key:
            raise ValueError(f"environment variable {key_env} is not set in the server process")
        return scan.scan(url, key, models=models, probes=tuple(probes or scan.PROBES))

    def check_setup(self, benchmarks: list[str], models: list[dict] | None = None) -> dict:
        """``models``: [{"model", "capabilities"}] as returned by scan_models (callable ones)."""
        if not isinstance(benchmarks, list) or not all(isinstance(b, str) for b in benchmarks):
            raise ValueError("benchmarks must be a list of benchmark_id strings")
        if models is not None:
            if not isinstance(models, list):
                raise ValueError("models must be a list of model dicts")
            for item in models:
                if not isinstance(item, dict) or not isinstance(item.get("model"), str) or not item["model"]:
                    raise ValueError(f"each model entry must be a dict with a non-empty string 'model': {item!r}")
                caps = item.get("capabilities")
                if caps is not None and (not isinstance(caps, (list, tuple)) or not all(isinstance(c, str) for c in caps)):
                    raise ValueError(f"model 'capabilities' must be a list of strings: {item!r}")
        rows = {r["benchmark_id"]: r for r in catalog_view.search(data_root())}
        unknown = sorted(set(benchmarks) - set(rows))
        if unknown:
            raise ValueError(f"unknown benchmarks {unknown}")
        return catalog_view.requirements([rows[b] for b in benchmarks], models, catalog_view.host_facts())

    def _record_exit_code_locked(self, run_id: str, code: int) -> None:
        self._exit_codes.pop(run_id, None)
        self._exit_codes[run_id] = code
        while len(self._exit_codes) > MAX_EXIT_CODES:
            oldest = next(iter(self._exit_codes))
            self._exit_codes.pop(oldest, None)

    def _reap_finished(self, *, keep: str | None = None) -> None:
        with self._lock:
            finished: list[tuple[str, int]] = []
            for rid, proc in list(self._procs.items()):
                if rid == keep:
                    continue
                code = proc.poll()
                if code is not None:
                    finished.append((rid, code))
            for rid, code in finished:
                self._procs.pop(rid, None)
                self._record_exit_code_locked(rid, code)

    # ---- runs
    def start_run(self, benchmarks: list[str], config: str, models: list[str], limit: int = 2,
                  roles: dict | None = None, jobs: int = 1, cache: str | None = None) -> dict:
        self._reap_finished()
        if not isinstance(benchmarks, list):
            raise ValueError("invalid benchmarks: expected a list")
        if not isinstance(models, list):
            raise ValueError("invalid models: expected a list")
        _check(benchmarks, "benchmark")
        _check(models, "model")
        if roles is None:
            roles = {}
        elif not isinstance(roles, dict):
            raise ValueError("invalid roles: expected a dict")
        _check(list(roles) + list(roles.values()), "role")
        if type(limit) is not int or not 1 <= limit * len(benchmarks) * len(models) <= MAX_TASKS_PER_RUN:
            raise ValueError(f"limit x benchmarks x models must be between 1 and {MAX_TASKS_PER_RUN}")
        if type(jobs) is not int or not 1 <= jobs <= 64:
            raise ValueError("jobs must be an integer between 1 and 64")
        if not isinstance(config, str) or not config.strip():
            raise ValueError("config must be a path string")
        if not Path(config).is_file():
            raise ValueError(f"model config {config} not found")
        run_id = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
        folder = self.runs_dir / run_id
        folder.mkdir(parents=True)
        command = [sys.executable, "-m", "dynbench.cli.main", "--state-dir", str(self.state_dir), "bench", "run",
                   "--config", str(config), "--models", *models, "--limit", str(limit), "--jobs", str(jobs),
                   "--journal", str(folder / "journal.jsonl"), "--output", str(folder / "report.json")]
        for b in benchmarks:
            command += ["--select", b]
        for name, config_id in roles.items():
            command += ["--role", f"{name}={config_id}"]
        if cache:
            _check([cache], "cache salt")
            command += ["--cache", cache]
        (folder / "request.json").write_text(json.dumps({"benchmarks": benchmarks, "models": models, "limit": limit,
                                                         "roles": roles, "jobs": jobs, "cache": cache}, indent=2))
        with (folder / "log.txt").open("w") as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, cwd=os.getcwd())
        (folder / "pid").write_text(str(process.pid), encoding="utf-8")
        with self._lock:
            self._procs[run_id] = process
        return {"run_id": run_id, "planned_tasks": limit * len(benchmarks) * len(models)}

    def run_status(self, run_id: str) -> dict:
        _check_run_id(run_id)
        self._reap_finished(keep=run_id)
        runs_root = self.runs_dir.resolve()
        folder = (self.runs_dir / run_id).resolve()
        if not folder.is_relative_to(runs_root) or not folder.is_dir():
            raise ValueError(f"unknown run {run_id}")
        journal = folder / "journal.jsonl"
        rows = []
        if journal.exists():
            for line in journal.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except ValueError:
                    continue
        with self._lock:
            process = self._procs.get(run_id)
            recorded_code = self._exit_codes.get(run_id)
        if process is not None:
            code = process.poll()
            if code is not None:
                with self._lock:
                    self._procs.pop(run_id, None)
                    self._record_exit_code_locked(run_id, code)
        else:
            code = recorded_code
        report = folder / "report.json"
        if report.exists():
            state = "finished"
        elif code is not None:
            state = "failed"
        elif process is None:
            state = "unknown (server restarted)"
        else:
            state = "running"
        out = {"run_id": run_id, "state": state, "rows": len(rows),
               "passed": sum(r.get("passed") is True for r in rows), "failed": sum(r.get("passed") is False for r in rows),
               "unscored": sum(r.get("passed") is None for r in rows)}
        if state == "failed":
            log_file = folder / "log.txt"
            out["log_tail"] = log_file.read_text(errors="replace")[-1500:] if log_file.exists() else ""
        if report.exists():
            data = json.loads(report.read_text())
            out["per_benchmark"] = {m["model_config_id"]: {b: f"{v['passed']}/{v['calls']}" for b, v in m["per_benchmark"].items()}
                                    for m in data["models"]}
            out["journal"] = str(journal)
        return out

    def screen(self, journals: list[str], min_attempts: int = 1) -> dict:
        from ..selection.screen import load_rows, screen
        allowed_root = self.state_dir.resolve()
        safe_paths: list[Path] = []
        for raw in journals:
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError(f"invalid journal path: {raw!r}")
            candidate = Path(raw)
            resolved = candidate.resolve() if candidate.is_absolute() else (allowed_root / candidate).resolve()
            if not resolved.is_relative_to(allowed_root) or not resolved.is_file():
                raise ValueError(f"journal path must be an existing file under state_dir: {raw!r}")
            safe_paths.append(resolved)
        return screen(load_rows(safe_paths), min_attempts=min_attempts)


# name -> (description, JSON schema of the arguments)
SPECS = {
    "search_benchmarks": ("Search the DynBench catalog. Returns each benchmark's roles (e.g. judge), model input needs and host needs.",
                          {"type": "object", "properties": {"query": {"type": "string"}}}),
    "scan_models": ("List an OpenAI-compatible endpoint's models and probe text/image/tools with one small request each. "
                    "Pass the NAME of the environment variable that holds the key, never the key.",
                    {"type": "object", "required": ["url", "key_env"],
                     "properties": {"url": {"type": "string"}, "key_env": {"type": "string"},
                                    "models": {"type": "array", "items": {"type": "string"}},
                                    "probes": {"type": "array", "items": {"enum": list(scan.ALL_PROBES)}}}}),
    "check_setup": ("Say, per benchmark, whether it can run on this host with these models and what is missing.",
                    {"type": "object", "required": ["benchmarks"],
                     "properties": {"benchmarks": {"type": "array", "items": {"type": "string"}},
                                    "models": {"type": "array", "items": {"type": "object"}}}}),
    "start_run": ("Start a benchmark run in the background (paid requests). Returns a run_id for run_status.",
                  {"type": "object", "required": ["benchmarks", "config", "models"],
                   "properties": {"benchmarks": {"type": "array", "items": {"type": "string"}}, "config": {"type": "string"},
                                  "models": {"type": "array", "items": {"type": "string"}},
                                  "limit": {"type": "integer", "minimum": 1}, "jobs": {"type": "integer", "minimum": 1},
                                  "roles": {"type": "object", "additionalProperties": {"type": "string"}},
                                  "cache": {"type": "string"}}}),
    "run_status": ("Progress and, when finished, per-benchmark results of a run.",
                   {"type": "object", "required": ["run_id"], "properties": {"run_id": {"type": "string"}}}),
    "screen": ("SOTA-Fail screen over run journals: tasks no model solved, plus a scorecard per benchmark.",
               {"type": "object", "required": ["journals"],
                "properties": {"journals": {"type": "array", "items": {"type": "string"}},
                               "min_attempts": {"type": "integer", "minimum": 1}}}),
}


def call(tools: Tools, name: str, arguments: dict | None):
    if name not in SPECS:
        raise ValueError(f"unknown tool {name}")
    return getattr(tools, name)(**(arguments or {}))
