"""Offline regression unit tests for ifbench-upstream official prompt_level_loose grader parity."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "ifbench-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "ifbench-upstream.json"
SOURCE_PATH = BENCH_DIR / "source.json"
GRADER_PATH = BENCH_DIR / "grader.py"


class _FakeBaseInstruction:
    def __init__(self, instruction_id: str) -> None:
        self.id = instruction_id

    def build_description(self, **kwargs):
        return ""

    def get_instruction_args(self):
        return None


class _FakeCsvQuotes(_FakeBaseInstruction):
    """Requires every line to be comma-separated with quoted fields (fails if wrapped in ```csv fences)."""

    def check_following(self, value: str) -> bool:
        lines = [ln for ln in value.splitlines() if ln.strip()]
        if len(lines) < 2:
            return False
        for ln in lines:
            if ln.startswith("```") or '","' not in ln:
                return False
        return True


class _FakeLineIndent(_FakeBaseInstruction):
    """Requires strictly increasing leading-space indentation across lines (fails if wrapped in ```text fences)."""

    def check_following(self, value: str) -> bool:
        lines = [ln for ln in value.splitlines() if ln.strip()]
        if len(lines) < 3:
            return False
        indents = [len(ln) - len(ln.lstrip(" ")) for ln in lines]
        return all(indents[i] < indents[i + 1] for i in range(len(indents) - 1))


class _FakeSubBullets(_FakeBaseInstruction):
    """Exact replica of upstream SubBulletPointsChecker (passes vacuously if '*' is stripped)."""

    def check_following(self, value: str) -> bool:
        bullets = value.split("*")
        for bullet in bullets[1:]:
            if "-" not in bullet:
                return False
        return True


def _load_grader_with_fake_registry():
    fake_pkg = types.ModuleType("ifbench")
    fake_reg = types.ModuleType("ifbench.instructions_registry")
    fake_reg.INSTRUCTION_DICT = {
        "custom:csv_quotes": _FakeCsvQuotes,
        "format:line_indent": _FakeLineIndent,
        "format:sub-bullets": _FakeSubBullets,
    }
    fake_pkg.instructions_registry = fake_reg

    old_pkg = sys.modules.get("ifbench")
    old_reg = sys.modules.get("ifbench.instructions_registry")
    sys.modules["ifbench"] = fake_pkg
    sys.modules["ifbench.instructions_registry"] = fake_reg
    try:
        spec = importlib.util.spec_from_file_location("ifbench_grader_test_mod", GRADER_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if old_pkg is None:
            sys.modules.pop("ifbench", None)
        else:
            sys.modules["ifbench"] = old_pkg
        if old_reg is None:
            sys.modules.pop("ifbench.instructions_registry", None)
        else:
            sys.modules["ifbench.instructions_registry"] = old_reg


def test_loose_variants_match_official_evaluation_lib():
    g = _load_grader_with_fake_registry()
    text = "```csv\n*a*,*b*\n```"
    v_all = g._loose_variants(text, strip_asterisks=True)
    assert len(v_all) == 8
    assert v_all[0] == text
    assert v_all[1] == "```csv\na,b\n```"
    assert v_all[4] == "*a*,*b*"
    assert v_all[7] == "a,b"

    v_keep = g._loose_variants(text, strip_asterisks=False)
    assert len(v_keep) == 4
    assert all("*" in v for v in v_keep)
    assert v_keep[3] == "*a*,*b*"


def test_markdown_fenced_valid_outputs_pass_loose_while_recording_strict():
    g = _load_grader_with_fake_registry()

    fenced_csv = '```csv\n"col1","col2"\n"val1","val2"\n```'
    res_csv = g.grade(
        fenced_csv,
        {"instruction_id_list": ["custom:csv_quotes"], "kwargs": [{}]},
        {"question": "Output a quoted CSV."},
    )
    assert res_csv["passed"] is True
    assert res_csv["score"] == 1.0
    assert res_csv["detail"]["metric"] == "prompt_level_loose"
    assert res_csv["detail"]["prompt_loose"] is True
    assert res_csv["detail"]["prompt_strict"] is False
    assert res_csv["detail"]["instruction_loose"] == 1.0
    assert res_csv["detail"]["instruction_strict"] == 0.0

    fenced_indent = "```text\nalpha\n beta\n  gamma\n```"
    res_indent = g.grade(
        fenced_indent,
        {"instruction_id_list": ["format:line_indent"], "kwargs": [{}]},
        {"question": "Indent each line more than the previous line."},
    )
    assert res_indent["passed"] is True
    assert res_indent["detail"]["prompt_loose"] is True
    assert res_indent["detail"]["prompt_strict"] is False


def test_genuine_constraint_violations_still_fail_under_loose():
    g = _load_grader_with_fake_registry()

    bad_csv = "```csv\nnot a quoted csv at all\njust plain text\n```"
    res_bad_csv = g.grade(
        bad_csv,
        {"instruction_id_list": ["custom:csv_quotes"], "kwargs": [{}]},
        {"question": "Output a quoted CSV."},
    )
    assert res_bad_csv["passed"] is False
    assert res_bad_csv["score"] == 0.0
    assert res_bad_csv["detail"]["prompt_loose"] is False
    assert res_bad_csv["detail"]["prompt_strict"] is False

    bad_indent = "```text\n   too indented\n alpha\nbeta\n```"
    res_bad_indent = g.grade(
        bad_indent,
        {"instruction_id_list": ["format:line_indent"], "kwargs": [{}]},
        {"question": "Indent each line more than the previous line."},
    )
    assert res_bad_indent["passed"] is False
    assert res_bad_indent["detail"]["prompt_loose"] is False


def test_sub_bullets_allows_fenced_valid_output_and_rejects_missing_sub_bullets():
    g = _load_grader_with_fake_registry()

    fenced_valid = "```markdown\n* Main point one\n  - Detail one\n* Main point two\n  - Detail two\n```"
    res_good = g.grade(
        fenced_valid,
        {"instruction_id_list": ["format:sub-bullets"], "kwargs": [{}]},
        {"question": "Use * bullets and - sub-bullets."},
    )
    assert res_good["passed"] is True
    assert res_good["detail"]["prompt_loose"] is True

    # Genuine violation (no '-' sub-bullets) must NOT pass vacuously via '*' stripping.
    bad_bullets = "* alpha\n* beta\n* gamma\n* delta"
    res_bad = g.grade(
        bad_bullets,
        {"instruction_id_list": ["format:sub-bullets"], "kwargs": [{}]},
        {"question": "Use * bullets and - sub-bullets."},
    )
    assert res_bad["passed"] is False
    assert res_bad["detail"]["prompt_loose"] is False
    assert res_bad["detail"]["prompt_strict"] is False


def test_ifbench_entry_and_source_hashes_match_grader():
    expected_sha = hashlib.sha256(GRADER_PATH.read_bytes()).hexdigest()
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    assert entry["catalog"]["composition"]["grader"]["script"]["sha256"] == expected_sha
    assert source["grader"]["script_sha256"] == expected_sha
    assert "prompt_level_loose" in source["grader"]["metric"]
    assert not (BENCH_DIR / "tasks.jsonl").exists()
