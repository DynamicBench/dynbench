"""On-demand upstream fetcher for featurebench-upstream (LiberCoders/FeatureBench v1.1 fast split, MIT, 100 tasks).

Invoked by ``dynbench data pull --select featurebench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/featurebench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id featurebench-upstream [--limit N]

Downloads ``data/fast-00000-of-00001.parquet`` directly from
``hf://datasets/LiberCoders/FeatureBench@76b4a4566e04f4bcc13c35125d4f301791efa736`` (identical to
v1.1 tag ``6ed8be1152d3a159317122141dcbdfcfa911ba34``), verifies its exact SHA-256 digest,
pins all 18 official DockerHub image OCI digests from ``image_digests.json``, computes official
``gold_patch`` via ``preprocess_hf_patch``, and deterministically materializes gitignored
``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

HF_REPO = "LiberCoders/FeatureBench"
HF_REVISION = "76b4a4566e04f4bcc13c35125d4f301791efa736"
PARQUET_PATH = "data/fast-00000-of-00001.parquet"
PARQUET_NAME = "fast-00000-of-00001.parquet"
PARQUET_SHA256 = "d775855a031b0fb5932ff7fdf4512ce733fbc6716528395bf15cbad22df5d2c3"
PARQUET_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{PARQUET_PATH}"

EXPECTED_TOTAL_ROWS = 100

MAP_REPO_TO_PARSER: dict[str, str] = {
    "mesonbuild/meson": "pytest_subfailed",
    "pydantic/pydantic": "pytest_verbose",
}
MAP_REPO_TO_TEST_CMD: dict[str, str] = {
    "pydantic/pydantic": "pytest -rA -v --color=no",
}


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


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_hf_token(env: dict[str, str]) -> str | None:
    tok = (env.get("HF_TOKEN") or env.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if tok:
        return tok
    tok_path = Path.home() / ".cache" / "huggingface" / "token"
    if tok_path.is_file():
        val = tok_path.read_text(encoding="utf-8").strip()
        if val:
            return val
    return None


def _ensure_parquet(raw_dir: Path, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / PARQUET_NAME,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / PARQUET_NAME,
        repo_root / "data" / "benchmarks" / "_assets" / PARQUET_SHA256,
        repo_root / ".local" / "state" / "assets" / PARQUET_SHA256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([base / benchmark_id / "raw" / PARQUET_NAME, base / "_assets" / PARQUET_SHA256])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == PARQUET_SHA256:
            return cand

    raw_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": "DynBench/1.0"}
    tok = _read_hf_token(env)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    dest = raw_dir / PARQUET_NAME
    last_err: Exception | None = None
    for attempt in range(4):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{PARQUET_NAME}.", suffix=".tmp", dir=str(raw_dir))
        tmp = Path(tmp_name)
        try:
            req = urllib.request.Request(PARQUET_URL, headers=headers)
            h = hashlib.sha256()
            with opener.open(req, timeout=180) as resp, os.fdopen(fd, "wb") as out:
                while chunk := resp.read(1 << 20):
                    h.update(chunk)
                    out.write(chunk)
            got = h.hexdigest()
            if got != PARQUET_SHA256:
                raise RuntimeError(f"SHA-256 mismatch for {PARQUET_NAME}: expected {PARQUET_SHA256}, got {got}")
            os.replace(tmp, dest)
            return dest
        except (urllib.error.URLError, OSError) as exc:
            last_err = exc
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(2 ** attempt)
        except Exception:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            raise
    raise RuntimeError(f"failed to download {PARQUET_URL}: {last_err}")


def _reverse_unified_patch(patch_text: str) -> str:
    if not patch_text:
        return patch_text
    hunk_re = re.compile(r"^@@ -(\d+(?:,\d+)?) \+(\d+(?:,\d+)?) @@(.*)$")
    out: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith("--- "):
            out.append("+++ " + line[4:])
        elif line.startswith("+++ "):
            out.append("--- " + line[4:])
        elif (m := hunk_re.match(line)) is not None:
            old_r, new_r, tail = m.groups()
            out.append(f"@@ -{new_r} +{old_r} @@{tail}")
        elif line.startswith("new file mode "):
            out.append(line.replace("new file mode ", "deleted file mode ", 1))
        elif line.startswith("deleted file mode "):
            out.append(line.replace("deleted file mode ", "new file mode ", 1))
        elif line.startswith("old mode "):
            out.append(line.replace("old mode ", "new mode ", 1))
        elif line.startswith("new mode "):
            out.append(line.replace("new mode ", "old mode ", 1))
        elif line.startswith("rename from "):
            out.append(line.replace("rename from ", "rename to ", 1))
        elif line.startswith("rename to "):
            out.append(line.replace("rename to ", "rename from ", 1))
        elif line.startswith("copy from "):
            out.append(line.replace("copy from ", "copy to ", 1))
        elif line.startswith("copy to "):
            out.append(line.replace("copy to ", "copy from ", 1))
        elif line.startswith("+") and not line.startswith("+++ "):
            out.append("-" + line[1:])
        elif line.startswith("-") and not line.startswith("--- "):
            out.append("+" + line[1:])
        else:
            out.append(line)
    return "\n".join(out) + ("\n" if patch_text.endswith("\n") else "")


def _norm_patch_path(path: str) -> str:
    p = str(path).strip()
    if p.startswith("a/") or p.startswith("b/"):
        p = p[2:]
    if p.startswith("./"):
        p = p[2:]
    return p


def _preprocess_hf_patch(patch_text: str, fail_to_pass: list[str]) -> str:
    reversed_patch = _reverse_unified_patch(patch_text)
    excluded = {_norm_patch_path(p).split("::", 1)[0] for p in fail_to_pass if isinstance(p, str) and p.strip()}
    if not reversed_patch or not excluded:
        return reversed_patch
    lines = reversed_patch.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        if not lines[i].startswith("diff --git "):
            out.append(lines[i])
            i += 1
            continue
        start = i
        i += 1
        while i < len(lines) and not lines[i].startswith("diff --git "):
            i += 1
        block = lines[start:i]
        parts = block[0].strip().split()
        drop = False
        if len(parts) >= 4:
            drop = _norm_patch_path(parts[2]) in excluded or _norm_patch_path(parts[3]) in excluded
        if not drop:
            out.extend(block)
    return "".join(out)


def _build_test_cmd(repo: str, repo_settings: dict[str, Any]) -> tuple[str, int]:
    base_cmd = MAP_REPO_TO_TEST_CMD.get(repo) or str(repo_settings.get("test_cmd") or "pytest -rA --tb=short --color=no")
    timeout_one = repo_settings.get("timeout_one", 10)
    if isinstance(timeout_one, int) and timeout_one > 0 and "--timeout=" not in base_cmd:
        cmd = f"{base_cmd} --timeout={timeout_one}"
    else:
        cmd = base_cmd
    if repo_settings.get("use_uv") and not cmd.lstrip().startswith("uv run "):
        cmd = f"uv run {cmd}"
    timeout_run = int(repo_settings.get("timeout_run") or 600)
    return cmd, timeout_run


def build_rows_from_parquet(
    parquet_path: Path,
    image_digests: dict[str, str],
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    tbl = pq.read_table(parquet_path)
    raw_rows = tbl.to_pylist()
    if len(raw_rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} rows in fast split, got {len(raw_rows)}")

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_rows:
        iid = str(item["instance_id"]).strip()
        if not iid.endswith(".lv1"):
            raise RuntimeError(f"expected Level-1 instance in fast split, got {iid!r}")
        task_id = f"featurebench:{iid}"
        if task_id in seen:
            raise RuntimeError(f"duplicate task_id {task_id!r}")
        seen.add(task_id)

        repo = str(item["repo"]).strip()
        img = str(item["image_name"]).strip()
        if img not in image_digests:
            raise RuntimeError(f"unpinned FeatureBench Docker image: {img!r}")
        digest = image_digests[img]
        image_ref = img if ":" in img.rsplit("/", 1)[-1] else f"{img}:latest"

        rs_raw = item.get("repo_settings") or "{}"
        repo_settings = json.loads(rs_raw) if isinstance(rs_raw, str) else dict(rs_raw)
        test_cmd, timeout_run = _build_test_cmd(repo, repo_settings)
        parser_name = MAP_REPO_TO_PARSER.get(repo, "pytest")

        f2p = [str(x).strip() for x in (item.get("FAIL_TO_PASS") or []) if str(x).strip()]
        p2p = [str(x).strip() for x in (item.get("PASS_TO_PASS") or []) if str(x).strip()]
        if not f2p:
            raise RuntimeError(f"{iid}: empty FAIL_TO_PASS")

        mask_patch = str(item.get("patch") or "")
        test_patch = str(item.get("test_patch") or "")
        gold_patch = _preprocess_hf_patch(mask_patch, f2p)
        if not gold_patch.strip():
            raise RuntimeError(f"{iid}: empty preprocessed gold_patch")

        rows.append({
            "task_id": task_id,
            "payload": {
                "instance_id": iid,
                "repo": repo,
                "level": 1,
                "image": image_ref,
                "image_digest": digest,
                "workdir": "/testbed",
                "problem_statement": str(item["problem_statement"]),
                "cpus": 4,
                "memory_mb": 8192,
                "pids": 1024,
            },
            "reference": {
                "instance_id": iid,
                "repo": repo,
                "base_commit": str(item.get("base_commit") or ""),
                "mask_patch": mask_patch,
                "gold_patch": gold_patch,
                "test_patch": test_patch,
                "FAIL_TO_PASS": f2p,
                "PASS_TO_PASS": p2p,
                "test_cmd": test_cmd,
                "timeout_run": timeout_run,
                "parser_name": parser_name,
            },
        })

    rows.sort(key=lambda r: r["task_id"])
    if limit is not None:
        rows = rows[:limit]
    return rows


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "featurebench-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    digests_path = Path(__file__).resolve().parent / "image_digests.json"
    image_digests = json.loads(digests_path.read_text(encoding="utf-8"))
    parquet_path = _ensure_parquet(raw_dir, benchmark_id=benchmark_id, env=env, proxy=proxy)
    rows = build_rows_from_parquet(parquet_path, image_digests, limit=limit)

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "tasks.jsonl"
    fd, tmp_name = tempfile.mkstemp(prefix=".tasks.jsonl.", suffix=".tmp", dir=str(out_dir))
    tmp = Path(tmp_name)
    h = hashlib.sha256()
    by_repo: dict[str, int] = {}
    try:
        with os.fdopen(fd, "wb") as fh:
            for r in rows:
                repo = r["payload"]["repo"]
                by_repo[repo] = by_repo.get(repo, 0) + 1
                line = (json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                h.update(line)
                fh.write(line)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "rows": len(rows),
        "repos": len(by_repo),
        "tasks_path": str(target),
        "tasks_sha256": h.hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize featurebench-upstream (LiberCoders/FeatureBench v1.1 fast split, 100 tasks)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="featurebench-upstream")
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
