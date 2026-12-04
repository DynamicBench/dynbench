"""On-demand upstream fetcher for tau2-bench-upstream (Sierra tau2-bench Telecom solo base split, MIT, 114 tasks).

Invoked by ``dynbench data pull --select tau2-bench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/tau2-bench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id tau2-bench-upstream [--limit N]

Downloads the pinned Telecom split files directly from
``sierra-research/tau2-bench@768f3d8fe8528b4f32a5096f9ed008ae50f48ead``, verifies exact SHA-256
digests, filters ``tasks.json`` to the official 114-task ``base`` split (``split_tasks.json["base"]``),
and materializes leak-free solo-mode tasks into gitignored ``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

COMMIT = "768f3d8fe8528b4f32a5096f9ed008ae50f48ead"
RAW_BASE = f"https://raw.githubusercontent.com/sierra-research/tau2-bench/{COMMIT}"

PINNED_FILES: dict[str, dict[str, str]] = {
    "tasks.json": {
        "url": f"{RAW_BASE}/data/tau2/domains/telecom/tasks.json",
        "sha256": "37e562e1ae3242577407e1303b1548bc64e7ea68e37d36173e6747990ceaf8a4",
    },
    "split_tasks.json": {
        "url": f"{RAW_BASE}/data/tau2/domains/telecom/split_tasks.json",
        "sha256": "605b488bb9a6acb3c7f4505240a855fdc8681d09aadb16a8f38b2efcfc5c3aec",
    },
    "main_policy_solo.md": {
        "url": f"{RAW_BASE}/data/tau2/domains/telecom/main_policy_solo.md",
        "sha256": "781296ae5419169cb64aac0c4fa2aa6129c78f3c1592f64abd80df6fbabb7042",
    },
    "tech_support_manual.md": {
        "url": f"{RAW_BASE}/data/tau2/domains/telecom/tech_support_manual.md",
        "sha256": "015a3ee49ec8c199c5e1a059c922081937b92cf3a5ea74fedbc4357816f389ba",
    },
}

EXPECTED_BASE_TASKS = 114


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and block HTTPS downgrades."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and (new_p.netloc or "").lower() != (old_p.netloc or "").lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_bytes_atomic(target: Path, data: bytes) -> None:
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


def _find_cached(raw_dir: Path, filename: str, expected_sha256: str, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / filename,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / filename,
        repo_root / "data" / "benchmarks" / "_assets" / expected_sha256,
        repo_root / ".local" / "state" / "assets" / expected_sha256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([
            base / benchmark_id / "raw" / filename,
            base / "_assets" / expected_sha256,
        ])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == expected_sha256:
            return cand
    return None


def _ensure_file(raw_dir: Path, filename: str, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    spec = PINNED_FILES[filename]
    cached = _find_cached(raw_dir, filename, spec["sha256"], benchmark_id, env)
    if cached is not None:
        return cached

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(spec["url"], headers={"User-Agent": "DynBench/1.0"})

    raw: bytes | None = None
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            with opener.open(req, timeout=120) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    if raw is None:
        raise RuntimeError(f"failed to fetch {filename} after 3 attempts: {last_err}") from last_err

    digest = _sha256_bytes(raw)
    if digest != spec["sha256"]:
        raise RuntimeError(f"SHA-256 mismatch for {filename}: expected {spec['sha256']}, got {digest}")

    dest = raw_dir / filename
    _write_bytes_atomic(dest, raw)
    return dest


def _map_env_assertion(ea: dict[str, Any]) -> tuple[str, Any]:
    """Map an official tau2 Telecom EnvAssertion to the observable env.state() key and value."""
    env_type = str(ea.get("env_type") or "")
    func_name = str(ea.get("func_name") or "")
    args = dict(ea.get("arguments") or {})
    assert_value = bool(ea.get("assert_value", True))

    if env_type == "user" and func_name == "assert_mobile_data_status":
        expected = bool(args["expected_status"])
        return "mobile_data_working", expected if assert_value else (not expected)
    if env_type == "user" and func_name == "assert_internet_speed":
        if float(args.get("expected_speed", 0)) != 200.0 or str(args.get("expected_desc", "")).lower() != "excellent":
            raise ValueError(f"unexpected assert_internet_speed args: {args}")
        return "internet_speed_excellent_200", assert_value
    if env_type == "assistant" and func_name == "assert_data_refueling_amount":
        if args.get("customer_id") != "C1001" or args.get("line_id") != "L1002" or not assert_value:
            raise ValueError(f"unexpected assert_data_refueling_amount spec: {ea}")
        return "data_refueling_gb_L1002", round(float(args["expected_amount"]), 6)
    if env_type == "user" and func_name == "assert_service_status":
        if not assert_value:
            raise ValueError(f"unexpected negated assert_service_status: {ea}")
        return "service_status", str(args["expected_status"])
    if env_type == "assistant" and func_name == "assert_no_overdue_bill":
        if args.get("overdue_bill_id") != "B1234321":
            raise ValueError(f"unexpected assert_no_overdue_bill args: {args}")
        return "bill_B1234321_no_overdue", assert_value
    if env_type == "user" and func_name == "assert_can_send_mms":
        expected = bool(args["expected_status"])
        return "can_send_mms", expected if assert_value else (not expected)
    raise ValueError(f"unmapped tau2 telecom env_assertion: {ea}")


def _extract_expected_state(task: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    ec = task.get("evaluation_criteria") or {}
    expected_state: dict[str, Any] = {}
    for ea in ec.get("env_assertions") or []:
        key, val = _map_env_assertion(ea)
        expected_state[key] = val

    reward_basis = set(ec.get("reward_basis") or [])
    if "ACTION" in reward_basis:
        action_names = {str(a.get("name") or "") for a in (ec.get("actions") or [])}
        if action_names != {"transfer_to_human_agents"}:
            raise ValueError(f"task {task['id']}: unexpected ACTION-graded actions {sorted(action_names)}")
        expected_state["transferred_to_human"] = True

    if not expected_state:
        raise ValueError(f"task {task['id']}: empty expected_state")
    keys = sorted(expected_state.keys())
    return expected_state, keys


def _build_solution_calls(task: dict[str, Any]) -> list[dict[str, Any]]:
    ec = task.get("evaluation_criteria") or {}
    actions = ec.get("actions") or []
    if not actions:
        raise ValueError(f"task {task['id']}: missing evaluation_criteria.actions")
    calls: list[dict[str, Any]] = []
    for act in actions:
        calls.append({
            "name": str(act["name"]),
            "arguments": dict(act.get("arguments") or {}),
        })
    return calls


def _build_negative_controls(solution_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Read-only lookup leaves the customer's issue unresolved.
    neg: list[dict[str, Any]] = [
        {
            "name": "readonly_lookup_only",
            "calls": [
                {"name": "get_customer_by_phone", "arguments": {"phone_number": "555-123-2002"}},
                {"name": "check_status_bar", "arguments": {}},
            ],
            "expected": False,
        }
    ]
    # If the reference requires multiple actions, verify that stopping after only the first action still fails.
    if len(solution_calls) >= 2:
        neg.append({
            "name": "incomplete_first_action_only",
            "calls": [solution_calls[0]],
            "expected": False,
        })
    return neg


def build_rows(
    tasks_path: Path,
    split_path: Path,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    all_tasks: list[dict[str, Any]] = json.loads(tasks_path.read_text(encoding="utf-8"))
    splits: dict[str, list[str]] = json.loads(split_path.read_text(encoding="utf-8"))
    base_ids: list[str] = list(splits["base"])
    if len(base_ids) != EXPECTED_BASE_TASKS:
        raise RuntimeError(f"expected {EXPECTED_BASE_TASKS} ids in telecom base split, got {len(base_ids)}")

    by_id = {str(t["id"]): t for t in all_tasks}
    rows: list[dict[str, Any]] = []
    seen_task_ids: set[str] = set()

    for idx, raw_id in enumerate(base_ids):
        if raw_id not in by_id:
            raise RuntimeError(f"split_tasks.json base id missing from tasks.json: {raw_id!r}")
        t = by_id[raw_id]
        ticket = str(t.get("ticket") or "").strip()
        if not ticket:
            raise ValueError(f"task {raw_id!r} missing solo ticket")

        init_state = t.get("initial_state") or {}
        if init_state.get("initialization_data") is not None:
            raise ValueError(f"task {raw_id!r} has unsupported initialization_data")
        init_actions = list(init_state.get("initialization_actions") or [])

        expected_state, grader_keys = _extract_expected_state(t)
        solution_calls = _build_solution_calls(t)
        call_controls = _build_negative_controls(solution_calls)

        # Leak-free stable task_id: index + short hash of upstream id (never embed root-cause names like airplane_mode_on).
        id_hash = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]
        task_id = f"tau2-telecom:{idx:03d}_{id_hash}"
        if task_id in seen_task_ids:
            raise RuntimeError(f"duplicate task_id {task_id!r}")
        seen_task_ids.add(task_id)

        # Category label for reference metadata only (not exposed in payload).
        category = raw_id.split("]", 1)[0].lstrip("[") if raw_id.startswith("[") else "telecom"

        rows.append({
            "task_id": task_id,
            "payload": {
                "domain": "telecom",
                "split": "base",
                "ticket": ticket,
                "environment": {
                    "initialization_actions": init_actions,
                },
            },
            "reference": {
                "upstream_id": raw_id,
                "category": category,
                "expected_state": expected_state,
                "composition": {
                    "grader": {
                        "keys": grader_keys,
                    }
                },
                "solution_calls": solution_calls,
                "call_controls": call_controls,
            },
        })

    if limit is not None:
        rows = rows[:limit]
    return rows


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "tau2-bench-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    paths = {
        name: _ensure_file(raw_dir, name, benchmark_id=benchmark_id, env=env, proxy=proxy)
        for name in PINNED_FILES
    }
    rows = build_rows(paths["tasks.json"], paths["split_tasks.json"], limit=limit)
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_bytes_atomic(target, text.encode("utf-8"))

    by_category: dict[str, int] = {}
    for r in rows:
        cat = r["reference"]["category"]
        by_category[cat] = by_category.get(cat, 0) + 1

    return {
        "rows": len(rows),
        "by_category": by_category,
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize tau2-bench-upstream Telecom base split (114 tasks)")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="tau2-bench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        env=env,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
