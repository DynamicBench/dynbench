"""On-demand upstream fetcher for devrev-enterprise-bench-upstream
(devrev/enterprise-bench@b603237f91c19f3deb34f307551f322ea7b8fa43, Apache-2.0, 42 tasks).

Invoked by ``dynbench data pull --select devrev-enterprise-bench-upstream`` via
``core.data._run_fetch_script``:

    python benchmarks/devrev-enterprise-bench-upstream/fetch.py \
        --out <dir> --raw-dir <dir> --benchmark-id devrev-enterprise-bench-upstream [--limit N]

Downloads the pinned official GitHub tarball for ``devrev/enterprise-bench`` at
commit ``b603237f91c19f3deb34f307551f322ea7b8fa43``, verifies the exact SHA-256 of
the tarball plus ``data.zip`` and ``mcp-servers.zip``, caches both archives into
DynBench's content-addressed asset store, and deterministically materializes all
42 official Enterprise-Bench 2.0 L1-L2 tasks into gitignored ``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import yaml

COMMIT = "b603237f91c19f3deb34f307551f322ea7b8fa43"
TARBALL_NAME = f"enterprise-bench-{COMMIT[:12]}.tar.gz"
TARBALL_URL = f"https://github.com/devrev/enterprise-bench/archive/{COMMIT}.tar.gz"
TARBALL_SHA256 = "3c69ddd2053d56c12119e43ecf76007229f17534ab78f4f7e11450732b31df33"
TARBALL_PREFIX = f"enterprise-bench-{COMMIT}/"

DATA_ZIP_URL = f"https://raw.githubusercontent.com/devrev/enterprise-bench/{COMMIT}/data.zip"
DATA_ZIP_SHA256 = "682ed699cf093202deecdea206c874d8aafc2978782d224958cc4cd872f34ece"

MCP_SERVERS_ZIP_URL = f"https://raw.githubusercontent.com/devrev/enterprise-bench/{COMMIT}/mcp-servers.zip"
MCP_SERVERS_ZIP_SHA256 = "7fabe233087ff32ab256d9d2df27f16df4aa15e415d3d37447b5b2b69ad577a1"

EXPECTED_TOTAL_ROWS = 42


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
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_cached_tarball(raw_dir: Path, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / TARBALL_NAME,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / TARBALL_NAME,
        repo_root / "data" / "benchmarks" / "_assets" / TARBALL_SHA256,
        repo_root / ".local" / "state" / "assets" / TARBALL_SHA256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([base / benchmark_id / "raw" / TARBALL_NAME, base / "_assets" / TARBALL_SHA256])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == TARBALL_SHA256:
            return cand
    return None


def _ensure_tarball(raw_dir: Path, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    cached = _find_cached_tarball(raw_dir, benchmark_id, env)
    if cached is not None:
        return cached
    raw_dir.mkdir(parents=True, exist_ok=True)
    dest = raw_dir / TARBALL_NAME
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)

    last_err: Exception | None = None
    for attempt in range(1, 4):
        fd, tmp_name = tempfile.mkstemp(prefix=".eb-tarball-", suffix=".tmp", dir=str(raw_dir))
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            req = urllib.request.Request(TARBALL_URL, headers={"User-Agent": "dynbench-fetch/1"})
            h = hashlib.sha256()
            with opener.open(req, timeout=180) as resp, tmp.open("wb") as out:
                while chunk := resp.read(1 << 20):
                    out.write(chunk)
                    h.update(chunk)
            digest = h.hexdigest()
            if digest != TARBALL_SHA256:
                raise RuntimeError(
                    f"downloaded {TARBALL_URL} sha256={digest}, expected pinned {TARBALL_SHA256}"
                )
            os.replace(tmp, dest)
            return dest
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            last_err = exc
            if attempt < 3:
                time.sleep(2 * attempt)
    raise RuntimeError(f"failed to fetch {TARBALL_URL}: {last_err}")


def _cache_asset_bytes(raw_bytes: bytes, expected_sha256: str, raw_dir: Path, env: dict[str, str]) -> None:
    """Verify exact SHA-256 and seed DynBench asset cache directories to avoid redundant downloads."""
    digest = _sha256_bytes(raw_bytes)
    if digest != expected_sha256:
        raise RuntimeError(f"extracted asset sha256={digest}, expected pinned {expected_sha256}")
    repo_root = Path(__file__).resolve().parents[2]
    targets = [
        repo_root / ".local" / "assets" / expected_sha256,
        repo_root / "data" / "benchmarks" / "_assets" / expected_sha256,
    ]
    state_dir = env.get("DYNBENCH_STATE_DIR")
    if state_dir:
        targets.append(Path(state_dir).expanduser() / "assets" / expected_sha256)
    for dest in targets:
        try:
            if dest.is_file() and _sha256_file(dest) == expected_sha256:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".asset-", suffix=".tmp", dir=str(dest.parent))
            os.close(fd)
            tmp = Path(tmp_name)
            try:
                tmp.write_bytes(raw_bytes)
                os.chmod(tmp, 0o644)
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
        except OSError:
            pass


def extract_user_question(instruction_md: str) -> str:
    """Extract the user prompt from upstream instruction.md, dropping Harbor HTTP-POST boilerplate."""
    text = re.sub(r"<!--.*?-->", "", instruction_md, flags=re.S).strip()
    marker = "## Initial user message"
    idx = text.find(marker)
    if idx != -1:
        body = text[idx + len(marker):].strip()
        if body:
            return body
    return text


def format_criteria_section(criteria_data: dict[str, Any]) -> str:
    """Format required_criteria, weighted_criteria, and knowledge_base identically to upstream judge_helper.py."""
    parts: list[str] = []
    kb = criteria_data.get("knowledge_base")
    if isinstance(kb, str) and kb.strip():
        parts.append(f"<TASK_CONTEXT>\n{kb.strip()}\n</TASK_CONTEXT>")

    req = criteria_data.get("required_criteria") or []
    if not isinstance(req, list) or not req:
        raise ValueError("criteria.yaml must contain non-empty required_criteria list")
    req_lines = ["**Required Criteria (ALL must be satisfied for PASS):**"]
    for i, item in enumerate(req, 1):
        text = str((item or {}).get("criterion", "")).strip()
        if not text:
            raise ValueError(f"empty required criterion at index {i}")
        req_lines.append(f"{i}. {text}")
    parts.append("\n".join(req_lines))

    weighted = criteria_data.get("weighted_criteria") or []
    if isinstance(weighted, list) and weighted:
        w_lines = ["**Weighted Criteria (evaluate and explain, but do NOT affect PASS/FAIL score):**"]
        for i, item in enumerate(weighted, 1):
            text = str((item or {}).get("criterion", "")).strip()
            if text:
                w_lines.append(f"{i}. {text}")
        if len(w_lines) > 1:
            parts.append("\n".join(w_lines))

    return "\n\n".join(parts)


def build_rows_from_tarball(tarball_path: Path, *, raw_dir: Path, env: dict[str, str], limit: int | None = None) -> list[dict[str, Any]]:
    tasks_files: dict[str, dict[str, bytes]] = {}
    data_zip_bytes: bytes | None = None
    mcp_zip_bytes: bytes | None = None

    with tarfile.open(tarball_path, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = member.name
            if not name.startswith(TARBALL_PREFIX):
                continue
            rel = name[len(TARBALL_PREFIX):]
            if rel == "data.zip":
                f = tf.extractfile(member)
                assert f is not None
                data_zip_bytes = f.read()
            elif rel == "mcp-servers.zip":
                f = tf.extractfile(member)
                assert f is not None
                mcp_zip_bytes = f.read()
            elif rel.startswith("tasks/"):
                parts = rel.split("/", 2)
                if len(parts) == 3:
                    slug, sub = parts[1], parts[2]
                    if sub in ("instruction.md", "task.toml", "tests/criteria.yaml", "tests/trajectory.json"):
                        f = tf.extractfile(member)
                        assert f is not None
                        tasks_files.setdefault(slug, {})[sub] = f.read()

    if data_zip_bytes is None or mcp_zip_bytes is None:
        raise RuntimeError("upstream tarball is missing data.zip or mcp-servers.zip")
    _cache_asset_bytes(data_zip_bytes, DATA_ZIP_SHA256, raw_dir, env)
    _cache_asset_bytes(mcp_zip_bytes, MCP_SERVERS_ZIP_SHA256, raw_dir, env)

    rows: list[dict[str, Any]] = []
    for slug in sorted(tasks_files):
        bundle = tasks_files[slug]
        for req_file in ("instruction.md", "task.toml", "tests/criteria.yaml", "tests/trajectory.json"):
            if req_file not in bundle:
                raise RuntimeError(f"task {slug!r} missing required file {req_file!r}")

        question = extract_user_question(bundle["instruction.md"].decode("utf-8"))
        toml_data = tomllib.loads(bundle["task.toml"].decode("utf-8"))
        criteria_data = yaml.safe_load(bundle["tests/criteria.yaml"].decode("utf-8"))
        traj_data = json.loads(bundle["tests/trajectory.json"].decode("utf-8"))

        turns = traj_data.get("turns") or []
        asst_turns = [str(t.get("content") or "").strip() for t in turns if str(t.get("role") or "").lower() == "assistant"]
        if not asst_turns or not asst_turns[-1]:
            raise RuntimeError(f"task {slug!r} has empty reference assistant response in trajectory.json")
        reference_answer = asst_turns[-1]
        criteria_section = format_criteria_section(criteria_data)

        meta = toml_data.get("metadata") or {}
        difficulty = str(meta.get("difficulty") or "unknown")
        category = str(meta.get("category") or "unknown")
        keywords = [str(k) for k in ((toml_data.get("task") or {}).get("keywords") or [])]
        level = "L2" if any("level-2" in k or "-l2-" in slug for k in keywords) or "-l2-" in slug else "L1"

        rows.append({
            "task_id": f"devrev-enterprise-bench:{slug}",
            "payload": {
                "question": question,
                "task_slug": slug,
                "level": level,
                "category": category,
                "difficulty": difficulty,
                "environment": {
                    "task_slug": slug,
                },
            },
            "reference": {
                "answer": reference_answer,
                "criteria_section": criteria_section,
                "call_controls": [
                    {
                        "name": "reference_answer_with_tools",
                        "calls": [
                            {"name": "pm_list_projects", "arguments": {}},
                            {"name": "crm_list_objects", "arguments": {}},
                        ],
                        "final_text": reference_answer,
                        "expected": True,
                    },
                    {
                        "name": "wrong_fabricated_answer",
                        "calls": [
                            {"name": "pm_list_projects", "arguments": {}},
                        ],
                        "final_text": (
                            "There are 0 matching records, $0 total ARR, and no open tickets, "
                            "accounts, or issues relevant to this request."
                        ),
                        "expected": False,
                    },
                    {
                        "name": "hedged_refusal",
                        "calls": [],
                        "final_text": (
                            "I do not have enough information to determine the answer to this question "
                            "and cannot verify any specific accounts, tickets, or figures."
                        ),
                        "expected": False,
                    },
                ],
            },
        })

    if len(rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} Enterprise-Bench 2.0 tasks, found {len(rows)}")
    if limit is not None and limit > 0:
        rows = rows[:limit]
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch DevRev Enterprise-Bench 2.0 tasks on demand")
    parser.add_argument("--out", required=True, help="Output directory for tasks.jsonl")
    parser.add_argument("--raw-dir", required=True, help="Cache directory for pinned raw upstream archives")
    parser.add_argument("--benchmark-id", default="devrev-enterprise-bench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    env = dict(os.environ)
    proxy = env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    tarball = _ensure_tarball(Path(args.raw_dir), benchmark_id=args.benchmark_id, env=env, proxy=proxy)
    rows = build_rows_from_tarball(tarball, raw_dir=Path(args.raw_dir), env=env, limit=args.limit)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "tasks.jsonl"
    body = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
    out_file.write_text(body, encoding="utf-8")
    digest = _sha256_bytes(body.encode("utf-8"))
    print(json.dumps({"benchmark_id": args.benchmark_id, "tasks_count": len(rows), "tasks_sha256": digest}))


if __name__ == "__main__":
    main()
