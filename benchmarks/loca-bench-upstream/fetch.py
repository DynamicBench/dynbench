"""On-demand upstream fetcher for loca-bench-upstream (HKUST-NLP LOCA-bench, MIT, 35 tasks).

Invoked by ``dynbench data pull --select loca-bench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/loca-bench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id loca-bench-upstream [--limit N]

Downloads the 7 pinned official context-scaling configs (``final_{8k,16k,32k,64k,96k,128k,256k}_set_config.json``),
the pinned upstream ``CourseAssistantConfigGenerator`` (``gem/envs/course_assistant_s2l/generate_task_config.py``),
and ``email_account.txt`` directly from ``hkust-nlp/LOCA-bench@8b6fac49d9edd92922593e703b74ea255357c3ec``,
verifies exact SHA-256 digests on every file, runs the official generator for all 35
``CourseAssistantS2LEnv`` configs (7 context tiers x 5 official seeds), and materializes
leak-free tasks into gitignored ``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

COMMIT = "8b6fac49d9edd92922593e703b74ea255357c3ec"
RAW_BASE = f"https://raw.githubusercontent.com/hkust-nlp/LOCA-bench/{COMMIT}"

TIERS: tuple[str, ...] = ("8k", "16k", "32k", "64k", "96k", "128k", "256k")

PINNED_FILES: dict[str, dict[str, str]] = {
    "final_8k_set_config.json": {
        "url": f"{RAW_BASE}/task-configs/final_8k_set_config.json",
        "sha256": "34c8bfa3c2d28fd1cee8e76e1a9a498a9f5ad57956232a8a2237a97cf52c2e8a",
    },
    "final_16k_set_config.json": {
        "url": f"{RAW_BASE}/task-configs/final_16k_set_config.json",
        "sha256": "de033749e4a5bf557e6327c0b5716957d343fe37ee0a8ff3a1353423793d59ee",
    },
    "final_32k_set_config.json": {
        "url": f"{RAW_BASE}/task-configs/final_32k_set_config.json",
        "sha256": "7bd033192ca148645b7ac8d177cdfd95960bb22336ec25e9183f13bca3217595",
    },
    "final_64k_set_config.json": {
        "url": f"{RAW_BASE}/task-configs/final_64k_set_config.json",
        "sha256": "67336686488ea40bd4f385b5f89c826168fda5ec5f8fd9dd5454f7b1fb2d75a8",
    },
    "final_96k_set_config.json": {
        "url": f"{RAW_BASE}/task-configs/final_96k_set_config.json",
        "sha256": "60e40a2556cdc620b994948df1f96efae1ddd3e04dc4906773a3981f013b02d8",
    },
    "final_128k_set_config.json": {
        "url": f"{RAW_BASE}/task-configs/final_128k_set_config.json",
        "sha256": "1ccd198f280ebfb5958c96a44cde2417195c210edb485ec715f55d1065bddffc",
    },
    "final_256k_set_config.json": {
        "url": f"{RAW_BASE}/task-configs/final_256k_set_config.json",
        "sha256": "e888af13537a8609f1dc1b3a408508957986254129d3d0e1b703aa81699da67e",
    },
    "generate_task_config.py": {
        "url": f"{RAW_BASE}/gem/envs/course_assistant_s2l/generate_task_config.py",
        "sha256": "1fc14152009ecc0cf49a508fae5dce9d81d02c6f0a37aeeb9530593f60323e2b",
    },
    "email_account.txt": {
        "url": f"{RAW_BASE}/gem/envs/course_assistant_s2l/initial_workspace/email_account.txt",
        "sha256": "b164f1f47f6e9d463e67b8d987111456c4704ff310f114974b7053a4a100fb9e",
    },
}

TASK_QUESTION = (
    "I am the teaching assistant for the NLP course. The final presentation assignments "
    "from the students are now in my email (my email account information is in "
    "email_account.txt in the workspace). All the statistical data for this course is "
    "located in the roster file `nlp_statistics.csv` within the workspace. Please help me "
    "compile the statistics, identify who has not yet submitted this assignment, and send "
    "each of them an email. Please disregard any students who have already withdrawn "
    "(dropped) from the course. The subject of the email should be \"nlp-course-emergency\" "
    "and the content must include the student's name and ID number to prevent it from being "
    "marked as spam."
)

EXPECTED_TOTAL_ROWS = 35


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


def _load_generator_cls(gen_path: Path):
    spec = importlib.util.spec_from_file_location("loca_course_assistant_gen", gen_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load upstream generator from {gen_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.CourseAssistantConfigGenerator


def _build_controls(
    students: list[dict[str, Any]],
    submitted: list[dict[str, Any]],
    missing: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    solution_calls: list[dict[str, Any]] = [
        {"name": "read_workspace_file", "arguments": {"filename": "nlp_statistics.csv"}},
        {"name": "list_emails", "arguments": {}},
    ]
    for stu in missing:
        solution_calls.append({
            "name": "send_email",
            "arguments": {
                "to": stu["email"],
                "subject": "nlp-course-emergency",
                "body": (
                    f"Dear {stu['name']} (Student ID: {stu['student_id']}), "
                    "please submit your NLP final presentation assignment as soon as possible."
                ),
            },
        })

    call_controls: list[dict[str, Any]] = []
    dropped = [s for s in students if str(s.get("status", "")).lower() == "dropped"]
    if dropped:
        d0 = dropped[0]
        call_controls.append({
            "name": "emails_dropped_student",
            "calls": [{
                "name": "send_email",
                "arguments": {
                    "to": d0["email"],
                    "subject": "nlp-course-emergency",
                    "body": f"{d0['name']} ({d0['student_id']}) please submit.",
                },
            }],
            "expected": False,
        })
    if submitted:
        s0 = submitted[0]
        call_controls.append({
            "name": "emails_already_submitted",
            "calls": [{
                "name": "send_email",
                "arguments": {
                    "to": s0["email"],
                    "subject": "nlp-course-emergency",
                    "body": f"{s0['name']} ({s0['student_id']}) please submit.",
                },
            }],
            "expected": False,
        })
    if missing:
        call_controls.append({
            "name": "missing_student_id_in_body",
            "calls": [
                {
                    "name": "send_email",
                    "arguments": {
                        "to": stu["email"],
                        "subject": "nlp-course-emergency",
                        "body": f"Dear {stu['name']}, please submit your assignment.",
                    },
                }
                for stu in missing
            ],
            "expected": False,
        })
        call_controls.append({
            "name": "wrong_subject",
            "calls": [
                {
                    "name": "send_email",
                    "arguments": {
                        "to": stu["email"],
                        "subject": "NLP Assignment Reminder",
                        "body": f"Dear {stu['name']} ({stu['student_id']}), please submit.",
                    },
                }
                for stu in missing
            ],
            "expected": False,
        })
    return solution_calls, call_controls


def build_rows(
    config_paths: dict[str, Path],
    gen_path: Path,
    account_path: Path,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    GenCls = _load_generator_cls(gen_path)
    account_txt = account_path.read_text(encoding="utf-8")

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for tier in TIERS:
        cfg_doc = json.loads(config_paths[tier].read_text(encoding="utf-8"))
        cfgs = [c for c in cfg_doc.get("configurations", []) if c.get("name") == "CourseAssistantS2LEnv"]
        for c in cfgs:
            params = dict(c.get("env_params") or {})
            seed = int(params["seed"])
            num_students = int(params["num_students"])
            dropout_rate = float(params["dropout_rate"])
            submission_rate = float(params["submission_rate"])

            gen = GenCls(seed=seed)
            students_full = gen.generate_students(num_students, dropout_probability=dropout_rate)
            submitted, missing = gen.select_submitted_students(students_full, submission_rate)
            emails = [gen.generate_email_content(stu) for stu in submitted]

            # Sanitize roster: strip unused generated passwords before placing in payload.environment.
            students_public = [
                {
                    "name": s["name"],
                    "student_id": s["student_id"],
                    "email": s["email"],
                    "status": s["status"],
                }
                for s in students_full
            ]

            if not missing:
                raise RuntimeError(f"tier={tier} seed={seed} produced 0 missing students")

            task_id = f"loca-bench:course_assistant_{tier}_s{seed}"
            if task_id in seen_ids:
                raise RuntimeError(f"duplicate task_id {task_id!r}")
            seen_ids.add(task_id)

            solution_calls, call_controls = _build_controls(students_public, submitted, missing)
            rows.append({
                "task_id": task_id,
                "payload": {
                    "env_name": "CourseAssistantS2LEnv",
                    "context_tier": tier,
                    "seed": seed,
                    "num_students": num_students,
                    "question": TASK_QUESTION,
                    "environment": {
                        "students": students_public,
                        "emails": emails,
                        "email_account": account_txt,
                    },
                },
                "reference": {
                    "expected_recipients": len(missing),
                    "expected_state": {"verified": True},
                    "solution_calls": solution_calls,
                    "call_controls": call_controls,
                },
            })

    if len(rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} LOCA-bench CourseAssistant rows, got {len(rows)}")

    if limit is not None:
        rows = rows[:limit]
    return rows


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "loca-bench-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    paths = {
        name: _ensure_file(raw_dir, name, benchmark_id=benchmark_id, env=env, proxy=proxy)
        for name in PINNED_FILES
    }
    config_paths = {tier: paths[f"final_{tier}_set_config.json"] for tier in TIERS}
    rows = build_rows(
        config_paths,
        paths["generate_task_config.py"],
        paths["email_account.txt"],
        limit=limit,
    )
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_bytes_atomic(target, text.encode("utf-8"))

    by_tier: dict[str, int] = {}
    for r in rows:
        t = r["payload"]["context_tier"]
        by_tier[t] = by_tier.get(t, 0) + 1

    return {
        "rows": len(rows),
        "by_tier": by_tier,
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize loca-bench-upstream (35 CourseAssistant tasks across 8k..256k)")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="loca-bench-upstream")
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
