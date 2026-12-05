"""On-demand upstream fetcher for swe-rebench-v2-upstream (nebius/SWE-rebench-V2, CC-BY-4.0, 32,079 tasks).

Invoked by ``dynbench data pull --select swe-rebench-v2-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/swe-rebench-v2-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id swe-rebench-v2-upstream [--limit N]

Downloads ``data/train-00000-of-00001.parquet`` directly from
``hf://datasets/nebius/SWE-rebench-V2@d7608f017a29ab256400ad4b73d5248d97204966``, verifies its
exact SHA-256 digest, and deterministically materializes all 32,079 multilingual SWE tasks across
20 languages into gitignored ``<out>/tasks.jsonl`` with zero leakage of patches or hidden tests.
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

HF_REPO = "nebius/SWE-rebench-V2"
HF_REVISION = "d7608f017a29ab256400ad4b73d5248d97204966"
PARQUET_REL = "data/train-00000-of-00001.parquet"
PARQUET_NAME = "train-00000-of-00001.parquet"
PARQUET_SHA256 = "0e0bf9355f892ad74ae98d4e1c404f39fd6654a8e351ee3e6ab162e4a64cd3ad"
PARQUET_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{PARQUET_REL}"

EXPECTED_TOTAL_ROWS = 32079

# Immutable OCI manifest digests for representative certified tasks across languages (Python, Go, Rust).
CERTIFY_IMAGE_DIGESTS: dict[str, str] = {
    "wtforms__wtforms-614": "sha256:466fa242b02c74b073523eb1d7d50c22ba965795c35701e5baff05ed37a0e138",
    "d5__tengo-221": "sha256:cf55efe1d58c54fa7ac31e4480eff516608f36f543373613452f7d719c5ef261",
    "dtolnay__cxx-839": "sha256:ed701a9605d3c2332c4cb212197f3681f595445d8f6d333b926ef94c9d999692",
}

PARQUET_COLUMNS = [
    "instance_id",
    "repo",
    "base_commit",
    "language",
    "license",
    "image_name",
    "problem_statement",
    "pr_description",
    "patch",
    "test_patch",
    "FAIL_TO_PASS",
    "PASS_TO_PASS",
    "install_config",
]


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


def _find_cached_parquet(raw_dir: Path, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / PARQUET_NAME,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / PARQUET_NAME,
        repo_root / "data" / "benchmarks" / "_assets" / PARQUET_SHA256,
        repo_root / ".local" / "state" / "assets" / PARQUET_SHA256,
        repo_root / ".local" / "explore" / "swe_rebench_v2.parquet",
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([base / benchmark_id / "raw" / PARQUET_NAME, base / "_assets" / PARQUET_SHA256])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == PARQUET_SHA256:
            return cand
    return None


def _ensure_parquet(raw_dir: Path, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    cached = _find_cached_parquet(raw_dir, benchmark_id, env)
    if cached is not None:
        return cached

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
    fd, tmp_name = tempfile.mkstemp(prefix=f".{PARQUET_NAME}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    last_err: Exception | None = None
    try:
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(PARQUET_URL, headers=headers)
                h = hashlib.sha256()
                with opener.open(req, timeout=600) as resp, tmp.open("wb") as out:
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        h.update(chunk)
                        out.write(chunk)
                got = h.hexdigest()
                if got != PARQUET_SHA256:
                    raise RuntimeError(f"SHA-256 mismatch for {PARQUET_NAME}: expected {PARQUET_SHA256}, got {got}")
                os.replace(tmp, dest)
                return dest
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as err:
                last_err = err
                if attempt < 3:
                    time.sleep(attempt * 2)
        raise RuntimeError(f"failed to fetch {PARQUET_NAME} after 3 attempts: {last_err}") from last_err
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def row_to_task(row: dict[str, Any]) -> dict[str, Any]:
    instance_id = str(row["instance_id"]).strip()
    repo = str(row["repo"]).strip()
    if not instance_id or "/" not in repo:
        raise RuntimeError(f"invalid SWE-rebench-V2 row: instance_id={instance_id!r}, repo={repo!r}")
    workdir = f"/{repo.split('/', 1)[1]}"
    image = str(row["image_name"]).strip()
    if not image:
        raise RuntimeError(f"{instance_id}: missing image_name")

    ps = str(row.get("problem_statement") or "").strip()
    pr_desc = str(row.get("pr_description") or "").strip()
    statement = ps or pr_desc
    if not statement:
        raise RuntimeError(f"{instance_id}: both problem_statement and pr_description are empty")

    ic = row.get("install_config") or {}
    raw_cmd = ic.get("test_cmd")
    if isinstance(raw_cmd, list):
        test_cmd = "\n".join(str(x) for x in raw_cmd if str(x).strip())
    else:
        test_cmd = str(raw_cmd or "").strip()
    log_parser = str(ic.get("log_parser") or "").strip()
    if not test_cmd or not log_parser:
        raise RuntimeError(f"{instance_id}: missing install_config.test_cmd or log_parser")

    f2p = [str(x) for x in (row.get("FAIL_TO_PASS") or [])]
    p2p = [str(x) for x in (row.get("PASS_TO_PASS") or [])]
    if not f2p:
        raise RuntimeError(f"{instance_id}: empty FAIL_TO_PASS")

    patch = str(row.get("patch") or "")
    test_patch = str(row.get("test_patch") or "")
    if not patch.strip() or not test_patch.strip():
        raise RuntimeError(f"{instance_id}: empty patch or test_patch")

    payload: dict[str, Any] = {
        "instance_id": instance_id,
        "repo": repo,
        "language": str(row.get("language") or ""),
        "license": str(row.get("license") or ""),
        "base_commit": str(row.get("base_commit") or ""),
        "workdir": workdir,
        "image": image,
        "problem_statement": statement,
    }
    if instance_id in CERTIFY_IMAGE_DIGESTS:
        payload["image_digest"] = CERTIFY_IMAGE_DIGESTS[instance_id]

    return {
        "task_id": f"swe-rebench-v2:{instance_id}",
        "payload": payload,
        "reference": {
            "grader_mode": "swe-rebench-v2",
            "instance_id": instance_id,
            "patch": patch,
            "test_patch": test_patch,
            "test_cmd": test_cmd,
            "log_parser": log_parser,
            "FAIL_TO_PASS": f2p,
            "PASS_TO_PASS": p2p,
            "timeout_sec": 600,
        },
    }


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "swe-rebench-v2-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    import pyarrow.parquet as pq

    parquet_path = _ensure_parquet(raw_dir, benchmark_id=benchmark_id, env=env, proxy=proxy)
    pf = pq.ParquetFile(parquet_path)
    total_rows = pf.metadata.num_rows
    if total_rows != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} rows in {PARQUET_NAME}, got {total_rows}")

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "tasks.jsonl"
    fd, tmp_name = tempfile.mkstemp(prefix=".tasks.jsonl.", suffix=".tmp", dir=str(out_dir))
    tmp = Path(tmp_name)
    h = hashlib.sha256()
    seen_ids: set[str] = set()
    by_language: dict[str, int] = {}
    written = 0
    pr_desc_fallbacks = 0

    try:
        with os.fdopen(fd, "wb") as fh:
            for batch in pf.iter_batches(batch_size=512, columns=PARQUET_COLUMNS):
                for row in batch.to_pylist():
                    if limit is not None and written >= limit:
                        break
                    if not str(row.get("problem_statement") or "").strip():
                        pr_desc_fallbacks += 1
                    task = row_to_task(row)
                    tid = task["task_id"]
                    if tid in seen_ids:
                        raise RuntimeError(f"duplicate task_id {tid!r}")
                    seen_ids.add(tid)
                    lang = task["payload"]["language"]
                    by_language[lang] = by_language.get(lang, 0) + 1
                    line = (json.dumps(task, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                    h.update(line)
                    fh.write(line)
                    written += 1
                if limit is not None and written >= limit:
                    break
        if limit is None and written != EXPECTED_TOTAL_ROWS:
            raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} materialized tasks, got {written}")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "rows": written,
        "by_language": dict(sorted(by_language.items(), key=lambda kv: (-kv[1], kv[0]))),
        "pr_description_fallbacks": pr_desc_fallbacks,
        "tasks_path": str(target),
        "tasks_sha256": h.hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize swe-rebench-v2-upstream (32,079 multilingual SWE tasks)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="swe-rebench-v2-upstream")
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
