"""On-demand upstream fetcher for swe-bench-multilingual-upstream (SWE-bench/SWE-bench_Multilingual, MIT, 300 tasks).

Invoked by ``dynbench data pull --select swe-bench-multilingual-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/swe-bench-multilingual-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id swe-bench-multilingual-upstream [--limit N]

Downloads ``data/test-00000-of-00001.parquet`` directly from
``hf://datasets/SWE-bench/SWE-bench_Multilingual@846e647b9f33c0b51b739d005d13d85493c9af09``, verifies its
exact SHA-256 digest, and deterministically materializes all 300 official multilingual SWE tasks across
9 programming languages and 41 repositories into gitignored ``<out>/tasks.jsonl`` with zero leakage of
gold patches or hidden tests.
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

HF_REPO = "SWE-bench/SWE-bench_Multilingual"
HF_REVISION = "846e647b9f33c0b51b739d005d13d85493c9af09"
PARQUET_REL = "data/test-00000-of-00001.parquet"
PARQUET_NAME = "test-00000-of-00001.parquet"
PARQUET_SHA256 = "92abca7cb527b41a9f66d03a26ce441ff7319e3a49f985998fd56be4bb9b08b2"
PARQUET_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{PARQUET_REL}"

EXPECTED_TOTAL_ROWS = 300
EXPECTED_REPO_COUNT = 41
EXPECTED_LANGUAGE_COUNT = 9

_HEREDOC_EOF = "EOF_114329324912"
_START_MARKER_RE = re.compile(r"^(?:: '|echo ')>>>>> Start Test Output'$", re.M)
_END_MARKER_RE = re.compile(r"^(?:: '|echo ')>>>>> End Test Output'$", re.M)
_IMAGE_RE = re.compile(r"^swebench/sweb\.eval\.x86_64\.[a-z0-9._-]+_1776_[a-z0-9._-]+:latest$")

# Official 9-language classification matching SWE-bench/SWE-bench_Multilingual README.md (41 repositories, 300 tasks).
REPO_TO_LANGUAGE: dict[str, str] = {
    # Ruby (44 tasks, 6 repos)
    "faker-ruby/faker": "ruby",
    "fastlane/fastlane": "ruby",
    "fluent/fluentd": "ruby",
    "jekyll/jekyll": "ruby",
    "jordansissel/fpm": "ruby",
    "rubocop/rubocop": "ruby",
    # Rust (43 tasks, 7 repos)
    "astral-sh/ruff": "rust",
    "burntsushi/ripgrep": "rust",
    "nushell/nushell": "rust",
    "sharkdp/bat": "rust",
    "tokio-rs/axum": "rust",
    "tokio-rs/tokio": "rust",
    "uutils/coreutils": "rust",
    # PHP (43 tasks, 4 repos)
    "briannesbitt/carbon": "php",
    "laravel/framework": "php",
    "php-cs-fixer/php-cs-fixer": "php",
    "phpoffice/phpspreadsheet": "php",
    # Java (43 tasks, 6 repos)
    "apache/druid": "java",
    "apache/lucene": "java",
    "google/gson": "java",
    "javaparser/javaparser": "java",
    "projectlombok/lombok": "java",
    "reactivex/rxjava": "java",
    # Go (42 tasks, 5 repos)
    "caddyserver/caddy": "go",
    "gin-gonic/gin": "go",
    "gohugoio/hugo": "go",
    "hashicorp/terraform": "go",
    "prometheus/prometheus": "go",
    # C (30 tasks, 4 repos)
    "jqlang/jq": "c",
    "micropython/micropython": "c",
    "redis/redis": "c",
    "valkey-io/valkey": "c",
    # JavaScript (26 tasks, 3 repos)
    "axios/axios": "javascript",
    "mrdoob/three.js": "javascript",
    "preactjs/preact": "javascript",
    # TypeScript (17 tasks, 4 repos)
    "babel/babel": "typescript",
    "facebook/docusaurus": "typescript",
    "immutable-js/immutable-js": "typescript",
    "vuejs/core": "typescript",
    # C++ (12 tasks, 2 repos)
    "fmtlib/fmt": "cpp",
    "nlohmann/json": "cpp",
}

# All 17 directly-registered upstream swebench log parsers present in _swe_rebench_parsers.NAME_TO_PARSER.
DIRECT_LOG_PARSERS: frozenset[str] = frozenset({
    "parse_log_ant",
    "parse_log_cargo",
    "parse_log_doctest",
    "parse_log_googletest",
    "parse_log_gotest",
    "parse_log_gradle_custom",
    "parse_log_jest",
    "parse_log_jq",
    "parse_log_karma",
    "parse_log_maven",
    "parse_log_micropython_test",
    "parse_log_phpunit",
    "parse_log_redis",
    "parse_log_rspec_transformed_json",
    "parse_log_ruby_unit",
    "parse_log_tap",
    "parse_log_vitest",
})

# Exact per-PR dispatch from official swebench==4.1.0 for the 2 composite repo parsers.
JEKYLL_PR_TO_PARSER: dict[str, str] = {
    "8047": "parse_log_minitest",
    "8167": "parse_log_minitest",
    "9141": "parse_log_minitest",
    "8761": "parse_log_cucumber",
    "8771": "parse_log_cucumber",
}

IMMUTABLE_JS_PR_TO_PARSER: dict[str, str] = {
    "2005": "parse_log_jest_json",
    "2006": "parse_log_jest",
}

# Verified immutable Docker Hub OCI manifest digests for representative certified tasks (Go, Ruby, PHP).
CERTIFY_IMAGE_DIGESTS: dict[str, str] = {
    "gin-gonic__gin-3741": "sha256:97f695249048d35cb099e7f853402e2c1282507a26429383b7da9f44b1bacef8",
    "faker-ruby__faker-2970": "sha256:4c9de7f8645d9db69f5f2bd099bf7dc013c4b85723ca35aae78bb5339578261f",
    "briannesbitt__carbon-2762": "sha256:fa92fc203845dc9627265fe492e888f0cc294e4c85b019476b09eb7b43ad01d1",
}

PARQUET_COLUMNS = [
    "instance_id",
    "repo",
    "version",
    "base_commit",
    "image",
    "log_parser",
    "problem_statement",
    "patch",
    "test_patch",
    "eval_script",
    "FAIL_TO_PASS",
    "PASS_TO_PASS",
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


def resolve_log_parser(raw_parser: str, instance_id: str) -> str:
    """Resolve an upstream SWE-bench Multilingual log_parser to its concrete registered parser name."""
    parser = raw_parser.strip()
    if parser in DIRECT_LOG_PARSERS:
        return parser
    if parser == "parse_log_jekyll":
        pr_number = instance_id.rsplit("-", 1)[-1]
        resolved = JEKYLL_PR_TO_PARSER.get(pr_number)
        if not resolved:
            raise RuntimeError(f"{instance_id}: unmapped jekyll PR number {pr_number!r}")
        return resolved
    if parser == "parse_log_immutable_js":
        pr_number = instance_id.rsplit("-", 1)[-1]
        resolved = IMMUTABLE_JS_PR_TO_PARSER.get(pr_number)
        if not resolved:
            raise RuntimeError(f"{instance_id}: unmapped immutable-js PR number {pr_number!r}")
        return resolved
    raise RuntimeError(f"{instance_id}: unsupported upstream log_parser {parser!r}")


def extract_test_cmd(eval_script: str, instance_id: str) -> str:
    """Extract deterministic build + test commands from the official SWE-bench Multilingual eval_script.

    ``repo-patch`` restores test files, applies ``test_patch``, and executes ``test_cmd`` inside a
    subshell wrapped by ``DYN_START_TEST_OUTPUT`` / ``DYN_END_TEST_OUTPUT``. When the upstream
    ``eval_script`` contains compilation/build steps between applying ``test_patch`` and the start
    marker (e.g. ``cmake --build``, ``make build``, ``cargo build``, ``ant test.compile``), those
    steps execute first under ``set -e`` with output silenced so build failures abort before stale
    binaries can run and build logs never pollute the test-log parser.
    """
    parts = eval_script.split(_HEREDOC_EOF)
    if len(parts) != 3:
        raise RuntimeError(f"{instance_id}: unexpected eval_script heredoc structure (parts={len(parts)})")
    after_heredoc = parts[2]
    start_m = _START_MARKER_RE.search(after_heredoc)
    end_m = _END_MARKER_RE.search(after_heredoc)
    if not start_m or not end_m or end_m.start() <= start_m.end():
        raise RuntimeError(f"{instance_id}: missing Start/End Test Output markers in eval_script")

    setup_lines = [
        line.strip()
        for line in after_heredoc[: start_m.start()].splitlines()
        if line.strip() and line.strip() != "{ set +x; } 2>/dev/null"
    ]
    test_body = after_heredoc[start_m.end() : end_m.start()].strip()
    if not test_body:
        raise RuntimeError(f"{instance_id}: empty test command section in eval_script")

    if not setup_lines:
        return test_body

    setup_block = "\n".join(setup_lines)
    return f"set -e\n{{\n{setup_block}\n}} >/dev/null 2>&1\nset +e\n{test_body}"


def row_to_task(row: dict[str, Any]) -> dict[str, Any]:
    instance_id = str(row["instance_id"]).strip()
    repo = str(row["repo"]).strip()
    if not instance_id or "/" not in repo:
        raise RuntimeError(f"invalid SWE-bench Multilingual row: instance_id={instance_id!r}, repo={repo!r}")

    language = REPO_TO_LANGUAGE.get(repo)
    if not language:
        raise RuntimeError(f"{instance_id}: unmapped repository {repo!r}")

    image = str(row.get("image") or "").strip()
    if not _IMAGE_RE.fullmatch(image):
        raise RuntimeError(f"{instance_id}: unexpected official image name {image!r}")

    statement = str(row.get("problem_statement") or "").strip()
    if not statement:
        raise RuntimeError(f"{instance_id}: empty problem_statement")

    patch = str(row.get("patch") or "")
    test_patch = str(row.get("test_patch") or "")
    if not patch.strip() or not test_patch.strip():
        raise RuntimeError(f"{instance_id}: empty patch or test_patch")

    eval_script = str(row.get("eval_script") or "")
    test_cmd = extract_test_cmd(eval_script, instance_id)

    upstream_parser = str(row.get("log_parser") or "").strip()
    log_parser = resolve_log_parser(upstream_parser, instance_id)

    f2p = [str(x) for x in (row.get("FAIL_TO_PASS") or [])]
    p2p = [str(x) for x in (row.get("PASS_TO_PASS") or [])]
    if not f2p:
        raise RuntimeError(f"{instance_id}: empty FAIL_TO_PASS")

    payload: dict[str, Any] = {
        "instance_id": instance_id,
        "repo": repo,
        "version": str(row.get("version") or ""),
        "language": language,
        "base_commit": str(row.get("base_commit") or ""),
        "workdir": "/testbed",
        "image": image,
        "problem_statement": statement,
    }
    if instance_id in CERTIFY_IMAGE_DIGESTS:
        payload["image_digest"] = CERTIFY_IMAGE_DIGESTS[instance_id]

    return {
        "task_id": f"swe-bench-multilingual:{instance_id}",
        "payload": payload,
        "reference": {
            "grader_mode": "swe-rebench-v2",
            "instance_id": instance_id,
            "patch": patch,
            "test_patch": test_patch,
            "test_cmd": test_cmd,
            "log_parser": log_parser,
            "upstream_log_parser": upstream_parser,
            "FAIL_TO_PASS": f2p,
            "PASS_TO_PASS": p2p,
            "timeout_sec": 900,
        },
    }


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "swe-bench-multilingual-upstream",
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
    by_parser: dict[str, int] = {}
    repos: set[str] = set()
    written = 0

    try:
        with os.fdopen(fd, "wb") as fh:
            for batch in pf.iter_batches(batch_size=256, columns=PARQUET_COLUMNS):
                for row in batch.to_pylist():
                    if limit is not None and written >= limit:
                        break
                    task = row_to_task(row)
                    tid = task["task_id"]
                    if tid in seen_ids:
                        raise RuntimeError(f"duplicate task_id {tid!r}")
                    seen_ids.add(tid)
                    lang = task["payload"]["language"]
                    by_language[lang] = by_language.get(lang, 0) + 1
                    parser = task["reference"]["log_parser"]
                    by_parser[parser] = by_parser.get(parser, 0) + 1
                    repos.add(task["payload"]["repo"])
                    line = (json.dumps(task, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                    h.update(line)
                    fh.write(line)
                    written += 1
                if limit is not None and written >= limit:
                    break
        if limit is None:
            if written != EXPECTED_TOTAL_ROWS:
                raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} materialized tasks, got {written}")
            if len(repos) != EXPECTED_REPO_COUNT:
                raise RuntimeError(f"expected {EXPECTED_REPO_COUNT} unique repositories, got {len(repos)}")
            if len(by_language) != EXPECTED_LANGUAGE_COUNT:
                raise RuntimeError(f"expected {EXPECTED_LANGUAGE_COUNT} languages, got {len(by_language)}")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "rows": written,
        "repositories": len(repos),
        "by_language": dict(sorted(by_language.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_parser": dict(sorted(by_parser.items(), key=lambda kv: (-kv[1], kv[0]))),
        "tasks_path": str(target),
        "tasks_sha256": h.hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize swe-bench-multilingual-upstream (300 official SWE-bench Multilingual tasks)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="swe-bench-multilingual-upstream")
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
