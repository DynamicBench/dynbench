"""On-demand upstream fetcher for gaia2-upstream (Meta GAIA2 Search validation split, 160 tasks).

Invoked by ``dynbench data pull --select gaia2-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/gaia2-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id gaia2-upstream [--limit N]

Downloads pinned ``search/validation-00000-of-00001.parquet`` directly from
``hf://datasets/meta-agents-research-environments/gaia2@78ea3bdbdeec2bdcd6afa5420915d8a22f23ed99``
(CC-BY-4.0), verifies its SHA-256 digest, strips all oracle ``events`` / ``execution_trace`` from
each scenario into sanitized per-task JSON files under ``<raw-dir>/scenarios/<id>.json`` (and
mirrors them into DynBench's content-addressed ``_assets/<sha256>`` cache), and materializes all
160 GAIA2-Search multi-app tasks into gitignored ``data/benchmarks/gaia2-upstream/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "meta-agents-research-environments/gaia2"
HF_REVISION = "78ea3bdbdeec2bdcd6afa5420915d8a22f23ed99"
PARQUET_RELPATH = "search/validation-00000-of-00001.parquet"
PARQUET_FILENAME = "search-validation-00000-of-00001.parquet"
PARQUET_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{PARQUET_RELPATH}"
PARQUET_SHA256 = "a8f2d1a0085a29b1e5de446d42187b0293d309c5e2b6722510c7ce005e625a14"
EXPECTED_TOTAL_ROWS = 160

# Representative tool-call sequences for the two ``certify_tasks`` (exercising Contacts,
# RentAFlat, City, and CloudDrive inside the real gaia2-cli Docker sandbox during controls).
CERTIFY_CALL_SEQUENCES: dict[str, list[dict]] = {
    "0006_hemtb6lwn3izyke84qxmwp2t1nrzoe2y": [
        {"name": "contacts", "arguments": {"args": ["--help"]}},
        {"name": "rent_a_flat", "arguments": {"args": ["--help"]}},
        {"name": "cloud_drive", "arguments": {"args": ["--help"]}},
    ],
    "0011_805s6ijrg2r7r97nsjwfgh88mgxucq82": [
        {"name": "city", "arguments": {"args": ["--help"]}},
        {"name": "rent_a_flat", "arguments": {"args": ["--help"]}},
    ],
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _write_atomic_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS -> non-HTTPS redirects and strip Authorization when crossing hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
        return next_req


def _find_cached_parquet(raw_dir: Path) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / PARQUET_FILENAME,
        repo_root / "data" / "benchmarks" / "_assets" / PARQUET_SHA256,
        repo_root / "data" / "benchmarks" / "gaia2-upstream" / "raw" / PARQUET_FILENAME,
    ]
    data_dir_env = os.environ.get("DYNBENCH_DATA_DIR")
    if data_dir_env:
        candidates.append(Path(data_dir_env).expanduser() / "_assets" / PARQUET_SHA256)
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == PARQUET_SHA256:
            return cand
    return None


def _download_parquet(raw_dir: Path, *, proxy: str | None = None, hf_token: str | None = None) -> Path:
    cached = _find_cached_parquet(raw_dir)
    if cached is not None:
        return cached

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
        _NoDowngradeRedirect(),
    )
    headers = {"User-Agent": "DynBench/1.0"}
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / PARQUET_FILENAME
    fd, tmp_name = tempfile.mkstemp(prefix=f".{PARQUET_FILENAME}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        req = urllib.request.Request(PARQUET_URL, headers=headers)
        with opener.open(req, timeout=300) as resp, tmp.open("wb") as handle:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                handle.write(chunk)
        actual = digest.hexdigest()
        if actual != PARQUET_SHA256:
            raise RuntimeError(
                f"upstream {PARQUET_FILENAME} sha256 mismatch: expected {PARQUET_SHA256}, got {actual}"
            )
        os.replace(tmp, target)
        return target
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _format_utc(start_time: float | int | None) -> tuple[str, str]:
    ts = float(start_time) if start_time is not None else 1728975600.0
    when = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
    return when.strftime("%A, %Y-%m-%d %H:%M:%S UTC"), when.strftime("%Y-%m-%d")


def sanitize_scenario(scenario: dict) -> dict:
    """Return an oracle-free copy of a GAIA2 scenario (metadata + apps + version only; zero events)."""
    return {
        "metadata": scenario.get("metadata") or {},
        "apps": scenario.get("apps") or [],
        "version": scenario.get("version") or "1.0",
    }


def extract_qa(scenario: dict, row_id: str) -> tuple[str, str]:
    """Extract the single USER prompt and AGENT send_message_to_user oracle answer from a Search scenario."""
    events = scenario.get("events") or []
    env_events = [e for e in events if e.get("event_type") == "ENV"]
    if env_events:
        raise ValueError(f"{row_id}: unexpected ENV events ({len(env_events)}) in GAIA2-Search scenario")
    user_events = [e for e in events if e.get("event_type") == "USER"]
    agent_events = [e for e in events if e.get("event_type") == "AGENT"]
    if len(user_events) != 1 or len(agent_events) != 1:
        raise ValueError(
            f"{row_id}: expected 1 USER and 1 AGENT event, got {len(user_events)} USER / {len(agent_events)} AGENT"
        )
    u_act = user_events[0].get("action") or {}
    a_act = agent_events[0].get("action") or {}
    if a_act.get("function") != "send_message_to_user":
        raise ValueError(f"{row_id}: expected send_message_to_user oracle, got {a_act.get('function')!r}")
    question = next((str(x.get("value", "")) for x in (u_act.get("args") or []) if x.get("name") == "content"), "")
    answer = next((str(x.get("value", "")) for x in (a_act.get("args") or []) if x.get("name") == "content"), "")
    if not question.strip() or not answer.strip():
        raise ValueError(f"{row_id}: empty question or oracle answer")
    return question.strip(), answer.strip()


def build_rows(
    parquet_path: Path,
    *,
    scenarios_dir: Path,
    asset_cache_dir: Path | None = None,
    benchmark_id: str = "gaia2-upstream",
    limit: int | None = None,
) -> list[dict]:
    """Parse GAIA2-Search parquet, emit sanitized per-task scenario JSONs, and build task rows."""
    import pyarrow.parquet as pq

    table = pq.read_table(parquet_path, columns=["id", "scenario_id", "split", "data"])
    ids = table["id"].to_pylist()
    scenario_ids = table["scenario_id"].to_pylist()
    splits = table["split"].to_pylist()
    data_blobs = table["data"].to_pylist()

    total = len(ids)
    if limit is None and total != EXPECTED_TOTAL_ROWS:
        raise ValueError(f"expected {EXPECTED_TOTAL_ROWS} GAIA2-Search rows, got {total}")

    scenarios_dir.mkdir(parents=True, exist_ok=True)
    if asset_cache_dir is not None:
        asset_cache_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict] = []
    seen_ids: set[str] = set()
    for idx in range(total):
        row_id = str(ids[idx]).strip()
        if not row_id or row_id in seen_ids:
            raise ValueError(f"row {idx}: invalid or duplicate id {row_id!r}")
        seen_ids.add(row_id)

        scenario_id = str(scenario_ids[idx]).strip()
        split = str(splits[idx]).strip()
        scenario = json.loads(data_blobs[idx])
        question, answer = extract_qa(scenario, row_id)

        defn = (scenario.get("metadata") or {}).get("definition") or {}
        current_time_str, today_date = _format_utc(defn.get("start_time"))

        sanitized = sanitize_scenario(scenario)
        sanitized_bytes = json.dumps(sanitized, ensure_ascii=True, sort_keys=True).encode("utf-8")
        scenario_sha = _sha256_bytes(sanitized_bytes)

        scenario_file = scenarios_dir / f"{row_id}.json"
        if not (scenario_file.is_file() and _sha256_file(scenario_file) == scenario_sha):
            _write_atomic_bytes(scenario_file, sanitized_bytes)
        if asset_cache_dir is not None:
            cached_asset = asset_cache_dir / scenario_sha
            if not (cached_asset.is_file() and _sha256_file(cached_asset) == scenario_sha):
                _write_atomic_bytes(cached_asset, sanitized_bytes)

        base_calls = CERTIFY_CALL_SEQUENCES.get(
            row_id,
            [{"name": "contacts", "arguments": {"args": ["--help"]}}],
        )
        solution_calls = [dict(c) for c in base_calls]
        solution_calls[-1] = {**solution_calls[-1], "final_text": answer}
        wrong_calls = [
            {
                "name": "contacts",
                "arguments": {"args": ["--help"]},
                "final_text": "I could not locate the requested information; the answer is 999999999.",
            }
        ]

        rows.append(
            {
                "task_id": f"gaia2-search:{row_id}",
                "benchmark_id": benchmark_id,
                "source_revision": HF_REVISION,
                "payload": {
                    "id": row_id,
                    "scenario_id": scenario_id,
                    "split": split,
                    "category": "search",
                    "current_time": current_time_str,
                    "today_date": today_date,
                    "question": question,
                    "environment": {
                        "id": row_id,
                        "scenario_id": scenario_id,
                    },
                    "_assets": {
                        "scenario_state": {
                            "source": f"file:data/benchmarks/{benchmark_id}/raw/scenarios/{row_id}.json",
                            "sha256": scenario_sha,
                            "format": "json",
                        }
                    },
                },
                "reference": {
                    "answer": answer,
                    "solution_calls": solution_calls,
                    "call_controls": [
                        {
                            "name": "wrong_answer",
                            "calls": wrong_calls,
                            "expected": False,
                        }
                    ],
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            break

    return rows


def render_jsonl(rows: list[dict]) -> str:
    # ensure_ascii=True escapes U+2028/U+2029 so str.splitlines() in JSONL loaders never splits a row.
    return "".join(json.dumps(r, ensure_ascii=True) + "\n" for r in rows)


def materialize(
    parquet_path: Path,
    out_dir: Path,
    *,
    raw_dir: Path,
    asset_cache_dir: Path | None = None,
    benchmark_id: str = "gaia2-upstream",
    limit: int | None = None,
) -> dict:
    rows = build_rows(
        parquet_path,
        scenarios_dir=raw_dir / "scenarios",
        asset_cache_dir=asset_cache_dir,
        benchmark_id=benchmark_id,
        limit=limit,
    )
    if not rows:
        raise RuntimeError(f"no upstream GAIA2-Search tasks found in {parquet_path}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_bytes(target, text.encode("utf-8"))
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize gaia2-upstream (GAIA2-Search) tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="gaia2-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    hf_token = (env.get("HF_TOKEN") or "").strip() or None

    parquet_path = _download_parquet(args.raw_dir, proxy=proxy, hf_token=hf_token)
    asset_cache = args.raw_dir.parent.parent / "_assets"
    summary = materialize(
        parquet_path,
        args.out,
        raw_dir=args.raw_dir,
        asset_cache_dir=asset_cache,
        benchmark_id=args.benchmark_id,
        limit=args.limit,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
