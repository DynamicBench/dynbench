"""Offline unit tests for bigcodebench-upstream fetch, grader, Dockerfile, and tmp_exec wiring."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "bigcodebench-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "bigcodebench-upstream.json"
SOURCE_PATH = BENCH_DIR / "source.json"
FETCH_PATH = BENCH_DIR / "fetch.py"
GRADER_PATH = BENCH_DIR / "grader.py"
DOCKERFILE_PATH = BENCH_DIR / "grader" / "Dockerfile"
REQS_PATH = BENCH_DIR / "grader" / "requirements.txt"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_fetch_selects_complete_prompt_and_prevents_solution_leak(tmp_path: Path, monkeypatch):
    mod = _load_module("bcb_upstream_fetch", FETCH_PATH)

    fake_rows = [
        {
            "task_id": "BigCodeBench/10",
            "instruct_prompt": "Write a function without requirements or examples.",
            "complete_prompt": (
                "import math\n"
                "def task_func(x):\n"
                '    """Compute sqrt(x).\n'
                "    Requirements:\n    - math\n"
                "    Example:\n    >>> task_func(9)\n    3.0\n"
                '    """\n'
            ),
            "code_prompt": "import math\ndef task_func(x):\n",
            "canonical_solution": "    return math.sqrt(x)  # SECRET_GOLD_BODY_10\n",
            "test": "import unittest\nclass TestCases(unittest.TestCase):\n    def test_ok(self): self.assertEqual(task_func(9), 3.0)\n",
            "entry_point": "task_func",
            "libs": "['math']",
        },
        {
            "task_id": "BigCodeBench/2",
            "instruct_prompt": "Stripped instruct prompt.",
            "complete_prompt": (
                "def helper(a, b):\n"
                '    """Add two integers.\n'
                "    Requirements:\n    - builtins\n"
                "    Example:\n    >>> helper(1, 2)\n    3\n"
                '    """\n'
            ),
            "code_prompt": "def helper(a, b):\n",
            "canonical_solution": "    return a + b  # SECRET_GOLD_BODY_2\n",
            "test": "import unittest\nclass TestCases(unittest.TestCase):\n    def test_add(self): self.assertEqual(helper(1, 2), 3)\n",
            "entry_point": "helper",
            "libs": ["builtins"],
        },
    ]

    class _FakeTable:
        def to_pylist(self):
            return list(fake_rows)

    fake_pq = SimpleNamespace(read_table=lambda _p: _FakeTable())
    monkeypatch.setitem(sys.modules, "pyarrow", SimpleNamespace(parquet=fake_pq))
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", fake_pq)

    raw_file = tmp_path / "dummy.parquet"
    raw_file.write_bytes(b"PAR1")

    rows = mod.build_rows(raw_file)
    # Sorted numerically by task index: BigCodeBench/2 before BigCodeBench/10.
    assert [r["task_id"] for r in rows] == ["bigcodebench:BigCodeBench/2", "bigcodebench:BigCodeBench/10"]

    for row in rows:
        payload = row["payload"]
        ref = row["reference"]
        assert payload["prompt_split"] == "complete"
        assert "Requirements:" in payload["question"]
        assert "Example:" in payload["question"]
        # Zero answer / solution body leakage into payload.
        assert "SECRET_GOLD_BODY" not in json.dumps(payload)
        assert "test" not in payload
        assert "answer" not in payload
        # Deterministic positive and negative controls.
        controls = {c["name"]: c for c in ref["controls"]}
        assert set(controls) == {"canonical_solution", "broken_stub"}
        assert controls["canonical_solution"]["expected"] is True
        assert controls["broken_stub"]["expected"] is False
        assert controls["canonical_solution"]["answer"] == ref["answer"]

    summary = mod.materialize(raw_file, tmp_path / "out")
    assert summary["rows"] == 2
    out_bytes = Path(summary["tasks_path"]).read_bytes()
    assert hashlib.sha256(out_bytes).hexdigest() == summary["tasks_sha256"]


def test_parse_libs_variants():
    mod = _load_module("bcb_upstream_fetch_libs", FETCH_PATH)
    assert mod._parse_libs(["numpy", "pandas"]) == ["numpy", "pandas"]
    assert mod._parse_libs("['scipy', 'seaborn']") == ["scipy", "seaborn"]
    assert mod._parse_libs("math") == ["math"]
    assert mod._parse_libs("   ") == []
    assert mod._parse_libs(None) == []


def test_extract_python_code_variants():
    mod = _load_module("bcb_upstream_grader", GRADER_PATH)

    # Strips <think>, prefers fenced python block defining entry_point.
    reply = (
        "<think>```python\ndef task_func(): return -1\n```</think>\n"
        "Helper:\n```python\nx = 1\n```\n"
        "Implementation:\n```python\ndef task_func(a):\n    return a + 1\n```\n"
        "Usage:\n```python\nprint(task_func(2))\n```"
    )
    assert mod._extract_python_code(reply, entry_point="task_func") == "def task_func(a):\n    return a + 1"

    # Unclosed fence.
    assert mod._extract_python_code("```python\ndef task_func(x):\n    return x * 2") == (
        "def task_func(x):\n    return x * 2"
    )

    # Raw Python with bare language header.
    assert mod._extract_python_code("python\ndef task_func(x):\n    return x\n") == "def task_func(x):\n    return x"

    # Prose followed by raw Python.
    prose = "Here is the function:\nimport math\ndef task_func(x):\n    return math.floor(x)\n"
    assert mod._extract_python_code(prose, entry_point="task_func") == (
        "import math\ndef task_func(x):\n    return math.floor(x)"
    )

    # Empty / whitespace.
    assert mod._extract_python_code("   ") == ""


def test_grade_pass_fail_and_sys_exit_anti_spoof():
    mod = _load_module("bcb_upstream_grader_run", GRADER_PATH)
    ref = {
        "entry_point": "task_func",
        "test": (
            "import unittest\n"
            "class TestCases(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(task_func(2, 3), 5)\n"
        ),
    }

    good = "```python\ndef task_func(a, b):\n    return a + b\n```"
    res_good = mod.grade(good, ref, {"entry_point": "task_func"})
    assert res_good["passed"] is True
    assert res_good["score"] == 1.0
    assert res_good["detail"]["tests_run"] == 1

    bad = "```python\ndef task_func(a, b):\n    return a - b\n```"
    res_bad = mod.grade(bad, ref, {"entry_point": "task_func"})
    assert res_bad["passed"] is False
    assert res_bad["score"] == 0.0

    # Candidate calling sys.exit(0) must NOT spoof a pass.
    spoof = "```python\nimport sys\nsys.exit(0)\ndef task_func(a, b):\n    return 0\n```"
    res_spoof = mod.grade(spoof, ref, {"entry_point": "task_func"})
    assert res_spoof["passed"] is False

    res_empty = mod.grade("", ref, {"entry_point": "task_func"})
    assert res_empty["passed"] is False


def test_dockerfile_requirements_and_entry_invariants():
    dockerfile = DOCKERFILE_PATH.read_text(encoding="utf-8")
    reqs = REQS_PATH.read_text(encoding="utf-8")
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))

    # Python 3.10 digest-pinned base image (NOT Python 3.12).
    assert "FROM python:3.10-slim@sha256:" in dockerfile
    assert "3.12" not in dockerfile
    for required_token in (
        "python3-tk",
        "libtk8.6",
        "TF_NUM_INTRAOP_THREADS=1",
        "TF_NUM_INTEROP_THREADS=1",
        "MPLBACKEND=Agg",
        "NLTK_DATA=/usr/share/nltk_data",
        "sys.version_info[:2] == (3, 10)",
    ):
        assert required_token in dockerfile, f"Missing {required_token!r} in Dockerfile"

    # Official BigCodeBench-compatible package pins.
    for pin in (
        "numpy==1.21.6",
        "scipy==1.8.1",
        "matplotlib==3.7.0",
        "seaborn==0.13.2",
        "scikit-learn==1.3.1",
        "wordcloud==1.9.3",
        "tensorflow-cpu==2.11.0",
        "keras==2.11.0",
    ):
        assert pin in reqs, f"Missing {pin!r} in requirements.txt"

    # Entry & source metadata consistency + pointer-only contract.
    grader_sha = hashlib.sha256(GRADER_PATH.read_bytes()).hexdigest()
    grader_cfg = entry["catalog"]["composition"]["grader"]
    assert grader_cfg["script"]["sha256"] == grader_sha
    assert source["grader"]["script_sha256"] == grader_sha
    assert entry["catalog"]["data_recipe"]["sha256"] == source["tasks_sha256"]
    assert grader_cfg["tmp_exec"] is True
    assert grader_cfg["pids_limit"] >= 256
    assert grader_cfg["timeout"] >= 240
    assert not (BENCH_DIR / "tasks.jsonl").exists()


def test_run_script_forwards_tmp_exec_for_direct_and_pooled_runners():
    from dynbench.compose.runners import run_script

    img = "dynbench/bigcodebench@sha256:" + "a" * 64

    # 1. Direct DockerRunner path (tmp_exec=True preserves network=none and read_only_root=True).
    captured = {}

    class _FakeRunner:
        def run(self, spec, task, **kwargs):
            captured["spec"] = spec
            return SimpleNamespace(
                status="completed",
                exit_code=0,
                image=spec.image,
                image_id="sha256:" + "b" * 64,
                stderr="",
                result={"passed": True, "score": 1.0, "detail": {}, "error": None},
            )

    ctx = SimpleNamespace(runner=_FakeRunner(), state_dir=Path("/tmp"), options={})
    out = run_script(ctx, img, {"script": "pass"}, "t1", "rid1", 120, pids_limit=256, tmp_exec=True)
    assert out["passed"] is True
    assert captured["spec"].tmp_exec is True
    assert captured["spec"].network == "none"
    assert captured["spec"].read_only_root is True
    assert captured["spec"].tmpfs_mb == 512

    # Default remains tmp_exec=False when omitted and gpus=False.
    run_script(ctx, img, {"script": "pass"}, "t2", "rid2", 120)
    assert captured["spec"].tmp_exec is False
    assert captured["spec"].tmpfs_mb == 256

    # 2. Pooled ContainerPool path.
    pool = MagicMock()
    pool.execute_stateless.return_value = {
        "status": "completed",
        "exit_code": 0,
        "stderr": "",
        "pool_reused": True,
        "result": {"passed": True, "score": 1.0, "detail": {}, "error": None},
    }
    ctx_pool = SimpleNamespace(runner=_FakeRunner(), state_dir=Path("/tmp"), options={"container_pool": pool})
    out_pool = run_script(ctx_pool, img, {"script": "pass"}, "t3", "rid3", 120, pids_limit=256, tmp_exec=True)
    assert out_pool["passed"] is True
    base_spec = pool.execute_stateless.call_args.args[0]
    assert base_spec.tmp_exec is True
    assert base_spec.network == "none"
    assert base_spec.read_only_root is True
    assert base_spec.tmpfs_mb == 512
