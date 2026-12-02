"""Inspect a candidate: pin its upstream revision and files, read a bounded sample of rows.

Only Hugging Face datasets are handled here (the source most new text benchmarks use). Data files
are fetched from the pinned commit and kept under ``<state>/intake/files/<sha256>``; the hash
recorded for each file is what conversion checks before reading a row again.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

from ..core.contracts import BenchmarkSource
from ..discovery.observers import HFDatasetObserver

DATA_SUFFIXES = (".jsonl", ".json", ".csv", ".parquet")
# JSON files that describe a dataset rather than hold its rows.
METADATA_FILES = {"dataset_infos.json", "dataset_info.json", "dataset_dict.json", "state.json", "config.json"}
MAX_FILE_BYTES = 256 * 1024 * 1024  # image datasets ship 100+ MB parquet shards
SAMPLE_ROWS = 5
MAX_FIELD_CHARS = 600


def _download(url: str, limit: int = MAX_FILE_BYTES) -> bytes:
    from ..core.env import hf_auth
    with urllib.request.urlopen(hf_auth(urllib.request.Request(url, headers={"User-Agent": "dynbench-intake"})), timeout=120) as r:
        body = r.read(limit + 1)
    if len(body) > limit:
        raise ValueError(f"{url} is larger than {limit // (1024 * 1024)} MiB")
    return body


def read_rows(path: Path, name: str) -> list[dict]:
    """Rows of one data file, by extension. JSON may be a list or an object holding one list."""
    if name.endswith(".parquet"):
        import pyarrow.parquet as pq
        return pq.read_table(path).to_pylist()
    text = path.read_text(encoding="utf-8")
    if name.endswith(".jsonl") or name.endswith("(gathered)"):
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    if name.endswith(".csv"):
        return list(csv.DictReader(io.StringIO(text)))
    data = json.loads(text)
    if isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list) and v and isinstance(v[0], dict)]
        if len(lists) != 1:
            raise ValueError(f"{name}: expected a list of rows or an object holding exactly one")
        data = lists[0]
    if not isinstance(data, list):
        raise ValueError(f"{name}: no rows")
    return data


def _short(value):
    if isinstance(value, str):
        return value if len(value) <= MAX_FIELD_CHARS else value[:MAX_FIELD_CHARS] + f"... [{len(value)} chars]"
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        if "bytes" in value and isinstance(value.get("bytes"), (bytes, bytearray)):
            return f"<binary {len(value['bytes'])} bytes>"
        return {k: _short(v) for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        shown = [_short(v) for v in value[:8]]
        return shown + ([f"... [{len(value)} items]"] if len(value) > 8 else [])
    return value


def plain(value):
    """JSON-safe copy of a row value: dates and decimals (parquet) become strings, bytes become a marker."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def profile(rows: list[dict]) -> dict:
    """Field names with types and how often they are filled, from all rows of a file."""
    fields: dict[str, dict] = {}
    for row in rows:
        for key, value in row.items():
            info = fields.setdefault(key, {"types": set(), "filled": 0})
            info["types"].add(type(value).__name__)
            info["filled"] += value not in (None, "", [], {})
    return {k: {"types": sorted(v["types"]), "filled": v["filled"]} for k, v in fields.items()}


def pick_files(files: dict[str, str]) -> list[str]:
    """Data files worth sampling: prefer test/eval splits, skip metadata and huge shard sets."""
    data = sorted(n for n in files if n.endswith(DATA_SUFFIXES) and not n.startswith(".")
                  and n.rsplit("/", 1)[-1] not in METADATA_FILES)
    preferred = [n for n in data if re.search(r"(^|[/_.-])(test|eval|validation|dev)([/_.-]|$)", n, re.I)]
    # Sharded splits (name-00001-of-00004): the first shard is enough to sample.
    seen, picked = set(), []
    for name in preferred or data:
        base = re.sub(r"-\d{5}-of-\d{5}", "", name)
        if base not in seen:
            seen.add(base)
            picked.append(name)
    return picked[:4]


def _sample_files(named_bodies, store: Path) -> list[dict]:
    files = []
    for name, body in named_bodies:
        sha = hashlib.sha256(body).hexdigest()
        path = store / sha
        path.write_bytes(body)
        try:
            rows = read_rows(path, name)
        except Exception as error:  # an unreadable file is reported, not fatal
            files.append({"name": name, "sha256": sha, "bytes": len(body), "error": f"{type(error).__name__}: {error}"[:300]})
            continue
        files.append({"name": name, "sha256": sha, "bytes": len(body), "rows": len(rows),
                      "fields": profile(rows), "sample": [plain(_short(r)) for r in rows[:SAMPLE_ROWS]]})
    if not any("rows" in f for f in files):
        raise ValueError("no readable data file (jsonl, json, csv or parquet) found")
    return files


def inspect(location: str, store: Path, *, opener=None, run=None) -> dict:
    """Dispatch by location: hf://datasets/..., git+https://github.com/owner/repo, or an https:// data file."""
    if location.startswith("hf://datasets/"):
        return inspect_hf(location, store, opener=opener)
    if location.startswith("git+https://"):
        return inspect_git(location, store, run=run)
    if location.startswith("https://") and location.split("?", 1)[0].endswith(DATA_SUFFIXES):
        return inspect_https(location, store)
    raise ValueError("intake inspects hf://datasets/..., git+https://<host>/<owner>/<repo> or an https:// data file")


def inspect_https(location: str, store: Path) -> dict:
    store.mkdir(parents=True, exist_ok=True)
    body = _download(location)
    name = location.split("?", 1)[0].rsplit("/", 1)[-1]
    files = _sample_files([(name, body)], store)
    sha = files[0]["sha256"]
    # A plain file has no revision of its own; its content hash is the pin.
    return {"dataset": location, "location": location, "revision": sha[:16], "license": "unknown",
            "upstream_files": {name: sha}, "files": files}


def inspect_git(location: str, store: Path, *, run=None) -> dict:
    """Shallow-clone the repository at HEAD, pin the commit, and sample its data files (no code is run)."""
    import os
    import subprocess
    import tempfile
    run = run or subprocess.run
    match = re.fullmatch(r"git\+(https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?", location)
    if not match:
        raise ValueError("git sources look like git+https://<host>/<owner>/<repo>")
    url = match.group(1)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false", "GIT_LFS_SKIP_SMUDGE": "1"}
    store.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="intake-git-") as tmp:
        done = run(["git", "clone", "--depth", "1", "--filter=blob:limit=64m", "-q", url, tmp],
                   capture_output=True, text=True, timeout=600, env=env)
        if done.returncode != 0:
            raise ValueError(f"git clone failed: {done.stderr.strip()[-300:]}")
        commit = run(["git", "-C", tmp, "rev-parse", "HEAD"], capture_output=True, text=True, env=env).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("cloned repository has no commit")
        root = Path(tmp)
        candidates = {p.relative_to(root).as_posix(): p for p in root.rglob("*")
                      if p.is_file() and ".git" not in p.parts and p.suffix in DATA_SUFFIXES
                      and p.stat().st_size <= MAX_FILE_BYTES}
        named = [(name, candidates[name].read_bytes()) for name in pick_files({n: "" for n in candidates})]
        layout = per_task_layout(root, candidates)
        if layout:
            # One JSON file per task (tasks/<id>/task.json): gathered into one JSONL so the mapping sees rows.
            named = [(layout[0], layout[1])] + named[:2]
        if not named:
            raise ValueError("no data file (jsonl, json, csv or parquet) in the repository")
        files = _sample_files(named, store)
        license_file = next((p for p in root.iterdir() if p.is_file() and p.name.upper().startswith(("LICENSE", "COPYING"))), None)
        if license_file:
            lines = license_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            license_ = lines[0][:80] if lines else "unknown"
        else:
            license_ = "unknown"
    return {"dataset": url, "location": location, "revision": commit, "license": license_,
            "upstream_files": {f["name"]: f["sha256"] for f in files}, "files": files}


def per_task_layout(root: Path, files: dict) -> tuple[str, bytes] | None:
    """Repositories that keep one task per JSON file: the largest group of same-named JSON objects as JSONL rows.

    The group's files must share a name (task.json, problem.json ...) under one top folder; each object gets
    ``_path`` (its folder) so a mapping can use it as a stable id. Schema files are skipped.
    """
    groups: dict[tuple, list] = {}
    for name in files:
        parts = name.split("/")
        if len(parts) >= 3 and name.endswith(".json") and "schema" not in parts[-1]:
            groups.setdefault((parts[0], parts[-1]), []).append(name)
    if not groups:
        return None
    (top, leaf), names = max(groups.items(), key=lambda kv: len(kv[1]))
    if len(names) < 20:
        return None
    lines = []
    for name in sorted(names)[:5000]:
        try:
            value = json.loads(files[name].read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(value, dict):
            lines.append(json.dumps({"_path": name.rsplit("/", 1)[0], **value}, ensure_ascii=False))
    if len(lines) < 20:
        return None
    return f"{top}/**/{leaf} (gathered)", ("\n".join(lines) + "\n").encode()


def inspect_hf(location: str, store: Path, *, opener=None) -> dict:
    match = re.fullmatch(r"hf://datasets/(.+)", location)
    if not match:
        raise ValueError("intake inspects Hugging Face datasets (hf://datasets/<owner>/<name>) for now")
    version, _ = HFDatasetObserver(opener).observe(BenchmarkSource("intake", "intake", location), None)
    dataset, revision = match.group(1), version.revision
    store.mkdir(parents=True, exist_ok=True)
    named, too_big = [], []
    for name in pick_files(version.assets["files"]):
        try:
            named.append((name, _download(f"https://huggingface.co/datasets/{dataset}/resolve/{revision}/{urllib.parse.quote(name)}")))
        except ValueError as error:  # over the size cap: list it, try the other files
            too_big.append({"name": name, "error": str(error)[:200]})
    files = _sample_files(named, store) + too_big
    return {"dataset": f"https://huggingface.co/datasets/{dataset}", "location": location, "revision": revision,
            "license": version.components.get("license", "unknown"), "upstream_files": version.assets["files"],
            "files": files}
