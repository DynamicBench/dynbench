"""Unit tests for arxivlean-upstream fetch and Lean 4.34.1 + Comparator grader."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _load_module(rel_path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GRADER = _load_module("benchmarks/arxivlean-upstream/grader.py", "arxivlean_grader")
FETCH = _load_module("benchmarks/arxivlean-upstream/fetch.py", "arxivlean_fetch")
ENV = _load_module("benchmarks/arxivlean-upstream/env.py", "arxivlean_env")

SAMPLE_FORMAL = (
    "import Mathlib\n\n"
    "def arxivleanConjecture : Prop :=\n"
    "  ∀ n : ℕ, n + 0 = n"
)


class ArXivLeanGraderTests(unittest.TestCase):
    def test_lean_tokens_masks_nested_comments_and_strings(self):
        masked = GRADER.lean_tokens('/- nested /- sorry -/ x -/\n-- axiom foo\n#check "native_decide"')
        self.assertNotIn("sorry", masked)
        self.assertNotIn("axiom", masked)
        self.assertNotIn("native_decide", masked)
        with self.assertRaises(ValueError):
            GRADER.lean_tokens("/- unterminated")

    def test_validate_statement_accepts_closed_conjecture_and_rejects_unsafe(self):
        GRADER.validate_statement(SAMPLE_FORMAL)
        for bad in (
            "import Mathlib\naxiom x : False\ndef arxivleanConjecture : Prop := False",
            "import Mathlib\ndef arxivleanConjecture : Prop := by sorry",
            "import Mathlib\nvariable (n : ℕ)\ndef arxivleanConjecture : Prop := n = n",
            "import Challenge\ndef arxivleanConjecture : Prop := True",
            "import Mathlib\ndef arxivleanConjecture : Prop := True\ntheorem arxivlean_proof : True := by trivial",
        ):
            with self.assertRaises(ValueError):
                GRADER.validate_statement(bad)

    def test_submission_code_and_verdict(self):
        code = f"{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  intro n; rfl"
        self.assertEqual(GRADER.submission_code(f"Here is the proof:\n```lean\n{code}\n```").strip(), code)
        self.assertEqual(GRADER.submission_verdict(code), "prove")
        disproof = f"{SAMPLE_FORMAL}\n\ntheorem arxivlean_disproof : Not arxivleanConjecture := by\n  intro h; exact h"
        self.assertEqual(GRADER.submission_verdict(disproof), "disprove")
        with self.assertRaises(ValueError):
            GRADER.submission_code("```lean\nfoo\n```\n```lean\nbar\n```")
        for bad in (
            "theorem arxivlean_or : Or P (Not P) := Classical.em P",
            "-- theorem arxivlean_proof : True := by trivial",
            "theorem arxivlean_proof : True := by trivial\ntheorem arxivlean_disproof : False := by sorry",
        ):
            with self.assertRaises(ValueError):
                GRADER.submission_verdict(bad)

    def test_target_statement_negates_whole_closed_conjecture(self):
        neg = GRADER.target_statement(SAMPLE_FORMAL, "disprove")
        self.assertIn("theorem arxivlean_disproof : Not arxivleanConjecture := by\n  sorry", neg)
        pos = GRADER.target_statement(SAMPLE_FORMAL, "prove")
        self.assertIn("theorem arxivlean_proof : arxivleanConjecture := by\n  sorry", pos)

    def test_grade_rejects_forbidden_tokens_before_comparator(self):
        with patch.object(GRADER, "runtime_identity", return_value=GRADER.EXPECTED_RUNTIME_IDENTITY):
            with patch.object(GRADER, "_run_comparator", side_effect=AssertionError("must not invoke comparator")):
                for body in ("by sorry", "by admit", "by native_decide"):
                    sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := {body}\n```"
                    res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
                    self.assertIs(res["passed"], False)
                    self.assertEqual(res["detail"]["status"], "rejected")

    def test_grade_positive_and_disproof_via_comparator(self):
        with patch.object(GRADER, "runtime_identity", return_value=GRADER.EXPECTED_RUNTIME_IDENTITY):
            with patch.object(GRADER, "_run_comparator", return_value=("verified", "")) as mock_cmp:
                sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  intro n; rfl\n```"
                res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
                self.assertIs(res["passed"], True)
                self.assertEqual(res["score"], 1.0)
                self.assertEqual(res["detail"], {"status": "verified", "verdict": "prove"})
                self.assertEqual(mock_cmp.call_args.args[2], "arxivlean_proof")

            with patch.object(GRADER, "_run_comparator", return_value=("verified", "")) as mock_cmp:
                sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_disproof : Not arxivleanConjecture := by\n  intro h; exact h\n```"
                res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
                self.assertIs(res["passed"], True)
                self.assertEqual(res["detail"], {"status": "verified", "verdict": "disprove"})
                self.assertEqual(mock_cmp.call_args.args[2], "arxivlean_disproof")

    def test_grade_runtime_mismatch_or_unavailable_is_unscored(self):
        bad_id = {**GRADER.EXPECTED_RUNTIME_IDENTITY, "mathlib_revision": "0" * 40}
        with patch.object(GRADER, "runtime_identity", return_value=bad_id):
            sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  intro n; rfl\n```"
            res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
            self.assertIsNone(res["passed"])
            self.assertEqual(res["detail"]["status"], "unverified")

        with patch.object(GRADER, "runtime_identity", return_value=GRADER.EXPECTED_RUNTIME_IDENTITY):
            with patch.object(GRADER, "_run_comparator", return_value=("unverified", "Comparator timed out")):
                sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  intro n; rfl\n```"
                res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
                self.assertIsNone(res["passed"])
                self.assertIn("timed out", res["error"])

    def test_fetch_controls_shape(self):
        controls = FETCH._controls_for(SAMPLE_FORMAL)
        names = [c["name"] for c in controls]
        self.assertEqual(names, ["sorry_proof", "axiom_cheat", "excluded_middle", "changed_definition"])
        self.assertTrue(all(c["expected"] is False for c in controls))

        call_controls = FETCH._call_controls_for(SAMPLE_FORMAL)
        self.assertEqual([c["name"] for c in call_controls], names)
        self.assertTrue(all(c["expected"] is False for c in call_controls))
        by_name = {c["name"]: c for c in call_controls}
        self.assertEqual(by_name["sorry_proof"]["calls"][0]["name"], "check_lean")
        self.assertEqual(by_name["changed_definition"]["calls"][0]["name"], "check_lean")
        self.assertIn("arxivleanConjecture", by_name["changed_definition"]["calls"][0]["arguments"]["code"])

    def test_env_helpers_and_readiness(self):
        fenced = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  intro n; rfl\n```"
        stripped = ENV.strip_markdown_fences(fenced)
        self.assertNotIn("```", stripped)
        src_with_imp, auto = ENV.normalize_lean_source(fenced)
        self.assertFalse(auto)
        self.assertTrue(src_with_imp.startswith("import Mathlib"))

        src_no_imp, auto2 = ENV.normalize_lean_source("def foo : Nat := 1")
        self.assertTrue(auto2)
        self.assertTrue(src_no_imp.startswith("import Mathlib\n\n"))

        ok_ready = ENV.readiness_summary(fenced)
        self.assertIn("verdict=prove (arxivlean_proof)", ok_ready)
        self.assertIn("forbidden_tokens=none", ok_ready)

        sorry_ready = ENV.readiness_summary(f"{SAMPLE_FORMAL}\ntheorem arxivlean_proof : arxivleanConjecture := by sorry")
        self.assertIn("forbidden_tokens=sorry", sorry_ready)

        missing_ready = ENV.readiness_summary("import Mathlib\n#check Nat")
        self.assertIn("verdict=MISSING", missing_ready)
        self.assertIn("arxivleanConjecture=MISSING", missing_ready)


class ArXivLeanEnvToolTests(unittest.TestCase):
    def test_env_check_lean_ok_error_and_timeout(self):
        import subprocess
        import tempfile
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "external" / "comparator_project"
            (proj / ".lake" / "packages").mkdir(parents=True)
            (proj / "lean-toolchain").write_text(f"{ENV.TOOLCHAIN}\n", encoding="utf-8")
            (proj / "lakefile.lean").write_text("import Lake\n", encoding="utf-8")
            (proj / "lake-manifest.json").write_text('{"packages":[{"name":"mathlib","rev":"0"}]}', encoding="utf-8")
            work = Path(td) / "work"

            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                if cmd == ["lean", "--print-prefix"]:
                    res.stdout = "/opt/lean\n"
                else:
                    res.stdout = "/opt/mathlib/olean\n"
                return res

            with patch.dict("os.environ", {"MATHARENA_LEAN_RUNTIME_ROOT": td, "ARXIVLEAN_ENV_WORKDIR": str(work)}):
                with patch.object(ENV, "verify_runtime_identity", return_value=ENV.EXPECTED_RUNTIME_IDENTITY):
                    with patch.object(ENV.subprocess, "run", side_effect=fake_run):
                        env = ENV.Environment({})
                        self.assertEqual([t["name"] for t in env.tools], ["check_lean"])

                        p_ok = MagicMock(pid=99999, returncode=0)
                        p_ok.communicate.return_value = ("", "")
                        with patch.object(ENV.subprocess, "Popen", return_value=p_ok):
                            out = env.call("check_lean", {"code": f"{SAMPLE_FORMAL}\ntheorem arxivlean_proof : arxivleanConjecture := by intro n; rfl"})
                        self.assertIn("STATUS: OK", out)
                        self.assertIn("verdict=prove", out)

                        p_err = MagicMock(pid=99999, returncode=1)
                        p_err.communicate.return_value = ("Check.lean:5:2: error: unsolved goals", "")
                        with patch.object(ENV.subprocess, "Popen", return_value=p_err):
                            out_err = env.call("check_lean", {"code": f"{SAMPLE_FORMAL}\ntheorem arxivlean_proof : arxivleanConjecture := by sorry"})
                        self.assertIn("STATUS: ERROR", out_err)
                        self.assertIn("unsolved goals", out_err)
                        self.assertIn("forbidden_tokens=sorry", out_err)

                        p_to = MagicMock(pid=99999, returncode=-9)
                        p_to.communicate.side_effect = [
                            subprocess.TimeoutExpired(cmd=["lean"], timeout=10),
                            ("partial", ""),
                        ]
                        with patch.object(ENV.subprocess, "Popen", return_value=p_to), patch.object(ENV.os, "killpg"):
                            out_to = env.call("check_lean", {"code": "import Mathlib\n#check Nat", "timeout_s": 10})
                        self.assertIn("STATUS: TIMEOUT", out_to)

                        st = env.state()
                        self.assertEqual(st["calls_made"], 3)
                        self.assertEqual(st["compiled_ok_count"], 1)
                        self.assertEqual(st["last_status"], "timeout")

                        with self.assertRaises(ValueError):
                            env.call("unknown_tool", {"code": "x"})
                        with self.assertRaises(ValueError):
                            env.call("check_lean", {"code": "   "})


if __name__ == "__main__":
    unittest.main()
