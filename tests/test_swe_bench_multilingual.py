"""Comprehensive unit tests for swe-bench-multilingual-upstream (SWE-bench/SWE-bench_Multilingual)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import urllib.request
from pathlib import Path

import pytest

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.base import get_kind
from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.benchmarks.kinds._swe_rebench_parsers import NAME_TO_PARSER
from dynbench.benchmarks.kinds.repo_patch import (
    END_MARKER,
    FORBIDDEN_PAYLOAD_KEYS,
    START_MARKER,
    VALID_DIGEST_RE,
    VALID_IMAGE_RE,
    VALID_SHA40_RE,
    RepoPatchTask,
    evaluate_swe_rebench_log,
)
from dynbench.execution.docker import DockerTask
from dynbench.execution.locality import default_locality_key, extract_image_refs
from dynbench.maintenance.periodic import audit_upstream_pins

REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = REPO_ROOT / "configs/benchmarks/entries/swe-bench-multilingual-upstream.json"
SOURCE_PATH = REPO_ROOT / "benchmarks/swe-bench-multilingual-upstream/source.json"
FETCH_PATH = REPO_ROOT / "benchmarks/swe-bench-multilingual-upstream/fetch.py"
MATERIALIZED_TASKS = REPO_ROOT / "data/benchmarks/swe-bench-multilingual-upstream/tasks.jsonl"

EXPECTED_BY_LANGUAGE = {
    "ruby": 44,
    "java": 43,
    "php": 43,
    "rust": 43,
    "go": 42,
    "c": 30,
    "javascript": 26,
    "typescript": 17,
    "cpp": 12,
}


def _load_fetch():
    spec = importlib.util.spec_from_file_location("swe_bench_multilingual_fetch", FETCH_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sample_eval_script(*, setup: str = "", test_cmd: str = "(go test -v .) | cat", echo_markers: bool = False) -> str:
    start = "echo '>>>>> Start Test Output'" if echo_markers else ": '>>>>> Start Test Output'"
    end = "echo '>>>>> End Test Output'" if echo_markers else ": '>>>>> End Test Output'"
    setup_block = f"{setup}\n" if setup else ""
    return (
        "#!/bin/bash\nset -uxo pipefail\ncd /testbed\n"
        "git apply --verbose --reject - <<'EOF_114329324912'\n"
        "diff --git a/test_a.go b/test_a.go\n+ok\n"
        "EOF_114329324912\n"
        f"{setup_block}{start}\n{test_cmd}\n{end}\n"
        "git checkout deadbeef test_a.go\n"
    )


def _sample_row(
    *,
    instance_id: str = "gin-gonic__gin-3741",
    repo: str = "gin-gonic/gin",
    image: str = "swebench/sweb.eval.x86_64.gin-gonic_1776_gin-3741:latest",
    log_parser: str = "parse_log_gotest",
    eval_script: str | None = None,
) -> dict:
    return {
        "instance_id": instance_id,
        "repo": repo,
        "version": "3741",
        "base_commit": "c2ba8f19ec19914b73290c53a32de479cd463555",
        "image": image,
        "log_parser": log_parser,
        "problem_statement": "Fix color logger handling when output is redirected.",
        "patch": "diff --git a/logger.go b/logger.go\n--- a/logger.go\n+++ b/logger.go\n@@ -1 +1 @@\n-old\n+new\n",
        "test_patch": "diff --git a/logger_test.go b/logger_test.go\n--- a/logger_test.go\n+++ b/logger_test.go\n@@ -1 +1 @@\n-old\n+new\n",
        "eval_script": eval_script or _sample_eval_script(),
        "FAIL_TO_PASS": ["TestColor"],
        "PASS_TO_PASS": ["TestLogger"],
    }


def test_entry_source_pointer_only_and_catalog_schema():
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    cat = entry["catalog"]

    # Pointer-only: no committed legacy tasks.jsonl stub
    assert not (REPO_ROOT / "benchmarks/swe-bench-multilingual-upstream/tasks.jsonl").exists()
    assert entry["schema"] == "dynbench-benchmark/v1"
    assert cat["benchmark_id"] == "swe-bench-multilingual-upstream"
    assert cat["task_kind"] == "repo-patch"
    assert cat["provenance"] == "upstream"
    assert cat["tasks"] == "data/benchmarks/swe-bench-multilingual-upstream/tasks.jsonl"
    assert cat["data_recipe"]["provider"] == "script"
    assert cat["data_recipe"]["script"] == "benchmarks/swe-bench-multilingual-upstream/fetch.py"
    assert cat["data_recipe"]["sha256"] == source["tasks_sha256"]
    assert cat["max_steps"] >= 80
    assert cat["host_needs"] == ["docker", "x86_64"]
    assert "t0-probe" not in cat["tags"]
    assert "roles" not in cat

    # Upstream tracking & pins
    assert entry["upstream"]["adapter"] == "pinned-slice"
    assert entry["upstream"]["observer"] == "hf-dataset"
    assert entry["upstream"]["license"] == "MIT"
    assert VALID_SHA40_RE.fullmatch(source["revision"])
    assert re.fullmatch(r"^[0-9a-f]{64}$", source["assets"]["parquet_sha256"])
    assert re.fullmatch(r"^[0-9a-f]{64}$", source["tasks_sha256"])
    assert source["tasks_count"] == 300
    assert source["dropped_count"] == 0
    assert source["repositories_count"] == 41
    assert source["by_language"] == EXPECTED_BY_LANGUAGE
    assert sum(source["by_language"].values()) == 300
    assert len(source["by_language"]) == 9
    assert len(cat["certify_tasks"]) == 3

    # Full catalog load & RepoPatchTask check_entry
    catalog = load_catalog(REPO_ROOT)
    loaded = select(catalog, ["swe-bench-multilingual-upstream"])[0]
    kind = get_kind(loaded["task_kind"])
    assert isinstance(kind, RepoPatchTask)
    kind.check_entry(REPO_ROOT, loaded)

    # Periodic pin audit accepts the updated entry cleanly
    pins_report = audit_upstream_pins(REPO_ROOT, only_certified=False)
    assert pins_report["ok"], pins_report
    assert "swe-bench-multilingual-upstream" not in pins_report["unpinned"]
    assert "swe-bench-multilingual-upstream" not in pins_report["unregistered_adapters"]


def test_redirect_handler_strips_auth_and_blocks_downgrade():
    mod = _load_fetch()
    handler = mod._NoDowngradeRedirect()

    # Cross-host redirect must strip Authorization header
    req = urllib.request.Request(
        "https://huggingface.co/datasets/SWE-bench/SWE-bench_Multilingual/resolve/rev/data.parquet",
        headers={"Authorization": "Bearer secret-token", "User-Agent": "DynBench/1.0"},
    )
    redirected = handler.redirect_request(
        req, None, 302, "Found", {}, "https://cdn-lfs.hf.co/blob/123"
    )
    assert redirected is not None
    assert not redirected.has_header("Authorization")
    assert redirected.get_header("User-agent") == "DynBench/1.0"

    # Same-host redirect preserves Authorization
    same_host = handler.redirect_request(
        req, None, 302, "Found", {}, "https://huggingface.co/other/path"
    )
    assert same_host is not None
    assert same_host.get_header("Authorization") == "Bearer secret-token"

    # HTTPS -> HTTP downgrade must raise
    with pytest.raises(RuntimeError, match="HTTPS downgrade"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://huggingface.co/insecure")

    # Unsupported scheme from HTTP must raise
    http_req = urllib.request.Request("http://example.com/start")
    with pytest.raises(RuntimeError, match="unsupported scheme"):
        handler.redirect_request(http_req, None, 302, "Found", {}, "file:///etc/passwd")


def test_parser_resolution_covers_all_19_upstream_parsers():
    mod = _load_fetch()
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))

    # All 17 direct parsers map to themselves and exist in NAME_TO_PARSER
    for parser_name in sorted(mod.DIRECT_LOG_PARSERS):
        assert mod.resolve_log_parser(parser_name, "org__repo-1") == parser_name
        assert parser_name in NAME_TO_PARSER

    # Composite jekyll dispatch
    for pr, expected in mod.JEKYLL_PR_TO_PARSER.items():
        resolved = mod.resolve_log_parser("parse_log_jekyll", f"jekyll__jekyll-{pr}")
        assert resolved == expected
        assert resolved in NAME_TO_PARSER

    # Composite immutable-js dispatch
    for pr, expected in mod.IMMUTABLE_JS_PR_TO_PARSER.items():
        resolved = mod.resolve_log_parser("parse_log_immutable_js", f"immutable-js__immutable-js-{pr}")
        assert resolved == expected
        assert resolved in NAME_TO_PARSER

    # Source metadata lists all 20 concrete parsers totaling 300 tasks
    counts = source["log_parser_mapping"]["counts_by_concrete_parser"]
    assert sum(counts.values()) == 300
    assert all(name in NAME_TO_PARSER for name in counts)

    with pytest.raises(RuntimeError, match="unsupported upstream log_parser"):
        mod.resolve_log_parser("parse_log_nonexistent", "org__repo-1")
    with pytest.raises(RuntimeError, match="unmapped jekyll PR"):
        mod.resolve_log_parser("parse_log_jekyll", "jekyll__jekyll-999999")


def test_extract_test_cmd_plain_setup_and_echo_markers():
    mod = _load_fetch()

    # Plain test command
    plain = mod.extract_test_cmd(_sample_eval_script(test_cmd="(go test -v .) | cat"), "gin-gonic__gin-1")
    assert plain == "(go test -v .) | cat"

    # Build setup commands wrapped with set -e + silenced output + set +e
    with_setup = mod.extract_test_cmd(
        _sample_eval_script(setup="mkdir -p build\ncmake --build build", test_cmd="(./build/test) | cat"),
        "fmtlib__fmt-1683",
    )
    assert with_setup.startswith("set -e\n{\nmkdir -p build\ncmake --build build\n} >/dev/null 2>&1\nset +e\n")
    assert with_setup.endswith("(./build/test) | cat")

    # echo marker variant (lucene-13170 / fastlane-21857)
    echo_cmd = mod.extract_test_cmd(
        _sample_eval_script(
            setup="{ set +x; } 2>/dev/null",
            test_cmd="(./gradlew test) 2>/tmp/swebench_test_stderr.log | cat",
            echo_markers=True,
        ),
        "apache__lucene-13170",
    )
    assert echo_cmd == "(./gradlew test) 2>/tmp/swebench_test_stderr.log | cat"


def test_row_to_task_zero_leak_acceleration_and_grader_compat():
    mod = _load_fetch()
    kind = RepoPatchTask()

    task_dict = mod.row_to_task(_sample_row())
    assert task_dict["task_id"] == "swe-bench-multilingual:gin-gonic__gin-3741"
    payload = task_dict["payload"]
    ref = task_dict["reference"]

    assert payload["workdir"] == "/testbed"
    assert payload["language"] == "go"
    assert VALID_IMAGE_RE.fullmatch(payload["image"])
    assert VALID_DIGEST_RE.fullmatch(payload["image_digest"])
    assert not (FORBIDDEN_PAYLOAD_KEYS & set(payload))
    assert ref["grader_mode"] == "swe-rebench-v2"
    assert ref["log_parser"] == "parse_log_gotest"
    assert ref["timeout_sec"] == 900

    record = ContainerTaskRecord(
        task=DockerTask(task_id=task_dict["task_id"], payload=payload, benchmark_id="swe-bench-multilingual-upstream"),
        reference=ref,
    )
    assert not kind.leaks(record, payload["problem_statement"])

    # Container acceleration compatibility (ImageLocality + AsyncImagePrefetcher)
    loc_key = default_locality_key(record)
    assert loc_key.startswith("image:swebench/sweb.eval.x86_64.gin-gonic_1776_gin-3741@sha256:")
    refs = extract_image_refs(record)
    assert len(refs) == 1 and "@sha256:" in refs[0]

    # Deterministic log grader evaluation check
    good_log = f"{START_MARKER}\n--- PASS: TestColor (0.01s)\n--- PASS: TestLogger (0.01s)\n{END_MARKER}\n"
    res_ok = evaluate_swe_rebench_log(good_log, ref["log_parser"], ref["FAIL_TO_PASS"], ref["PASS_TO_PASS"])
    assert res_ok["resolved"] is True
    assert res_ok["fail_to_pass"] == [1, 1]
    assert res_ok["pass_to_pass"] == [1, 1]

    bad_log = f"{START_MARKER}\n--- FAIL: TestColor (0.01s)\n--- PASS: TestLogger (0.01s)\n{END_MARKER}\n"
    res_fail = evaluate_swe_rebench_log(bad_log, ref["log_parser"], ref["FAIL_TO_PASS"], ref["PASS_TO_PASS"])
    assert res_fail["resolved"] is False


def test_repo_to_language_mapping_covers_all_41_repos_and_9_languages():
    mod = _load_fetch()
    assert len(mod.REPO_TO_LANGUAGE) == 41
    assert set(mod.REPO_TO_LANGUAGE.values()) == set(EXPECTED_BY_LANGUAGE.keys())


@pytest.mark.skipif(not MATERIALIZED_TASKS.is_file(), reason="on-demand tasks.jsonl not materialized")
def test_materialized_300_row_contract_zero_leaks_and_sha256():
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
    kind = RepoPatchTask()

    raw_bytes = MATERIALIZED_TASKS.read_bytes()
    assert hashlib.sha256(raw_bytes).hexdigest() == source["tasks_sha256"]

    rows = [json.loads(line) for line in raw_bytes.decode("utf-8").splitlines() if line.strip()]
    assert len(rows) == 300

    by_lang: dict[str, int] = {}
    repos: set[str] = set()
    ids: set[str] = set()
    for row in rows:
        tid = row["task_id"]
        assert tid not in ids
        ids.add(tid)
        payload = row["payload"]
        ref = row["reference"]
        assert not (FORBIDDEN_PAYLOAD_KEYS & set(payload))
        assert payload["workdir"] == "/testbed"
        assert VALID_IMAGE_RE.fullmatch(payload["image"])
        assert VALID_SHA40_RE.fullmatch(payload["base_commit"])
        assert ref["grader_mode"] == "swe-rebench-v2"
        assert ref["log_parser"] in NAME_TO_PARSER
        assert ref["test_cmd"].strip()
        assert ref["FAIL_TO_PASS"]
        rec = ContainerTaskRecord(
            task=DockerTask(task_id=tid, payload=payload, benchmark_id="swe-bench-multilingual-upstream"),
            reference=ref,
        )
        assert not kind.leaks(rec, payload["problem_statement"])
        by_lang[payload["language"]] = by_lang.get(payload["language"], 0) + 1
        repos.add(payload["repo"])

    assert len(repos) == 41
    assert by_lang == EXPECTED_BY_LANGUAGE
    for certify_tid in entry["certify_tasks"]:
        assert certify_tid in ids
        row = next(r for r in rows if r["task_id"] == certify_tid)
        assert VALID_DIGEST_RE.fullmatch(row["payload"]["image_digest"])
