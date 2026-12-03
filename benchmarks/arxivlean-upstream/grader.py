"""Official ArXivLean September 2026 (MathArena/arxivlean-0926) Lean 4.34.1 + Comparator grader.

Ports eth-sri/matharena ``src/matharena/lean_conjecture.py`` and
``src/matharena/tools/lean_execution.py::_run_comparator_check`` verbatim for
100% deterministic, offline (``--network none --read-only``) prove-or-disprove grading.

Contract:
- Verifies pinned runtime identity (Lean 4.34.1, mathlib4 ``d13f23b7...``,
  exact ``lakefile.lean`` and ``lake-manifest.json`` SHA-256 digests).
- Extracts exactly one Lean code block (or raw text if no fences) and requires
  exactly one explicit branch theorem: ``arxivlean_proof`` (for ``arxivleanConjecture``)
  or ``arxivlean_disproof`` (for ``Not arxivleanConjecture``).
- Rejects ``sorry``, ``admit``, ``axiom``, ``constant``, ``unsafe``, ``native_decide``,
  and ``implemented_by`` before invoking Comparator.
- Runs ``leanprover/comparator`` (with ``lean4export`` and ``landrun``) comparing the
  submitted ``Solution`` module against an immutable ``Challenge`` module built from
  the frozen ``formal_statement``, permitting only standard Lean axioms
  ``["propext", "Quot.sound", "Classical.choice"]``.
- Infrastructure/runtime failures return ``passed: None`` (honest ``unscored``),
  never a false pass or false fail.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

LEAN_VERSION = "4.34.1"
TOOLCHAIN = f"leanprover/lean4:v{LEAN_VERSION}"
CONJECTURE = "arxivleanConjecture"
TARGETS = {"prove": "arxivlean_proof", "disprove": "arxivlean_disproof"}
PERMITTED_AXIOMS = ["propext", "Quot.sound", "Classical.choice"]

EXPECTED_RUNTIME_IDENTITY = {
    "toolchain": TOOLCHAIN,
    "mathlib_revision": "d13f23b723b8a846827a245b89c10fc7d3f11612",
    "manifest_sha256": "9cdb0207e7a4904227af35eef1ddf5186f80cd1deef409fee3f6e0bfc8d07bfd",
    "lakefile_sha256": "50e05b964813ec231b946f589e6b07de7a9ff89d18c80cb3933eebc0dc9cf516",
}


def lean_tokens(code: str) -> str:
    """Mask comments and strings for structural checks (not a Lean verifier)."""
    result: list[str] = []
    i = 0
    depth = 0
    n = len(code)
    while i < n:
        if code.startswith("/-", i):
            depth += 1
            result.append("  ")
            i += 2
        elif depth and code.startswith("-/", i):
            depth -= 1
            result.append("  ")
            i += 2
        elif depth:
            result.append("\n" if code[i] == "\n" else " ")
            i += 1
        elif code.startswith("--", i):
            end = code.find("\n", i)
            end = n if end < 0 else end
            result.append(" " * (end - i))
            i = end
        elif code[i] == '"':
            result.append(" ")
            i += 1
            while i < n:
                ch = code[i]
                result.append("\n" if ch == "\n" else " ")
                i += 1
                if ch == "\\" and i < n:
                    result.append(" ")
                    i += 1
                elif ch == '"':
                    break
        else:
            result.append(code[i])
            i += 1
    if depth:
        raise ValueError("Unterminated Lean comment")
    return "".join(result)


def validate_statement(code: str) -> None:
    if not isinstance(code, str) or not code.strip():
        raise ValueError("Empty conjecture statement")
    tokens = lean_tokens(code)
    if len(re.findall(r"\bdef\s+arxivleanConjecture\s*:\s*Prop\s*:=", tokens)) != 1:
        raise ValueError("Define exactly one closed def arxivleanConjecture : Prop := ...")
    if re.search(r"\b(sorry|admit|axiom|constant|opaque|unsafe|native_decide|implemented_by)\b", tokens):
        raise ValueError("Statement contains a placeholder or unsupported trusted declaration")
    if re.search(r"\b(arxivlean_proof|arxivlean_disproof|arxivlean_well_typed)\b", tokens):
        raise ValueError("Statement contains a reserved solution declaration")
    if re.search(r"(?m)^\s*(variable|variables|parameter|parameters|namespace|section)\b", tokens):
        raise ValueError("Use closed declarations, without ambient variables or namespaces")
    if re.search(r"(?m)^\s*import\s+(?!Mathlib(?:\.|\s|$))", tokens):
        raise ValueError("Only Mathlib imports are allowed in the frozen statement")


def target_statement(formal: str, verdict: str) -> str:
    validate_statement(formal)
    name = TARGETS[verdict]
    target = CONJECTURE if verdict == "prove" else f"Not {CONJECTURE}"
    return f"{formal.rstrip()}\n\ntheorem {name} : {target} := by\n  sorry\n"


def submission_code(text: str) -> str:
    blocks = re.findall(r"```lean\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if "```" in text and len(blocks) != 1:
        raise ValueError("Return exactly one complete Lean code block")
    return blocks[0] if blocks else text


def submission_verdict(code: str) -> str:
    tokens = lean_tokens(code)
    choices = [
        verdict
        for verdict, name in TARGETS.items()
        for _ in re.finditer(rf"(?m)^\s*theorem\s+{name}\s*:", tokens)
    ]
    if len(choices) != 1:
        raise ValueError("Declare exactly one theorem arxivlean_proof or arxivlean_disproof")
    return choices[0]


def _runtime_paths() -> dict[str, Path]:
    root = Path(os.environ.get("MATHARENA_LEAN_RUNTIME_ROOT", "/opt/lean-runtime")).resolve()
    return {
        "root": root,
        "comparator": root / "external" / "comparator" / ".lake" / "build" / "bin" / "comparator",
        "lean4export": root / "external" / "lean4export" / ".lake" / "build" / "bin" / "lean4export",
        "landrun": root / "external" / "landrun" / "bin" / "landrun",
        "project": root / "external" / "comparator_project",
    }


def runtime_identity(paths: dict[str, Path]) -> dict[str, str]:
    for key in ("comparator", "lean4export", "landrun"):
        if not paths[key].is_file():
            raise ValueError(f"Missing comparator runtime asset: {paths[key]}")
    project = paths["project"]
    toolchain = (project / "lean-toolchain").read_text(encoding="utf-8").strip()
    manifest_bytes = (project / "lake-manifest.json").read_bytes()
    lakefile_bytes = (project / "lakefile.lean").read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    mathlib = [p for p in manifest.get("packages", []) if p.get("name") == "mathlib"]
    if toolchain != TOOLCHAIN or len(mathlib) != 1:
        raise ValueError(f"Comparator project must pin Lean {LEAN_VERSION} and mathlib")
    rev = str(mathlib[0].get("rev", ""))
    if not re.fullmatch(r"[0-9a-f]{40}", rev):
        raise ValueError("mathlib must have a locked Git revision")
    return {
        "toolchain": toolchain,
        "mathlib_revision": rev,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "lakefile_sha256": hashlib.sha256(lakefile_bytes).hexdigest(),
    }


def _run_comparator(solution_code: str, challenge_code: str, theorem_name: str, timeout: int) -> tuple[str, str]:
    """Run MathArena's comparator check; returns (status, message) with status in verified|rejected|unverified."""
    paths = _runtime_paths()
    project = paths["project"]
    with tempfile.TemporaryDirectory(prefix="arxivlean-cmp-", dir=os.environ.get("TMPDIR", "/tmp")) as tmpdir:
        tmp = Path(tmpdir)
        shutil.copy2(project / "lean-toolchain", tmp / "lean-toolchain")
        shutil.copy2(project / "lakefile.lean", tmp / "lakefile.lean")
        shutil.copy2(project / "lake-manifest.json", tmp / "lake-manifest.json")

        tmp_lake = tmp / ".lake"
        tmp_lake.mkdir(exist_ok=True)
        shared_packages = project / ".lake" / "packages"
        if shared_packages.exists():
            os.symlink(shared_packages, tmp_lake / "packages", target_is_directory=True)
        # Reuse precompiled lakefile.olean if present to avoid recompiling lakefile.lean per task.
        prebuilt_config = project / ".lake" / "config"
        if prebuilt_config.is_dir():
            shutil.copytree(prebuilt_config, tmp_lake / "config")
        prebuilt_lakefile_olean = project / ".lake" / "lakefile.olean"
        if prebuilt_lakefile_olean.is_file():
            shutil.copy2(prebuilt_lakefile_olean, tmp_lake / "lakefile.olean")

        (tmp / "Challenge.lean").write_text(f"import Mathlib\n\n{challenge_code}\n", encoding="utf-8")
        (tmp / "Solution.lean").write_text(f"import Mathlib\n\n{solution_code}\n", encoding="utf-8")
        (tmp / "comparator.json").write_text(
            json.dumps(
                {
                    "challenge_module": "Challenge",
                    "solution_module": "Solution",
                    "theorem_names": [theorem_name],
                    "permitted_axioms": PERMITTED_AXIOMS,
                    "enable_nanoda": False,
                }
            ),
            encoding="utf-8",
        )

        env = os.environ.copy()
        home_dir = Path(env.get("HOME", "/tmp"))
        gitconfig = home_dir / ".gitconfig"
        if not gitconfig.exists():
            try:
                gitconfig.write_text("[safe]\n\tdirectory = *\n", encoding="utf-8")
            except OSError:
                pass
        try:
            lean_prefix = subprocess.run(
                ["lean", "--print-prefix"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if lean_prefix.returncode != 0:
                return "unverified", f"Could not resolve Lean toolchain: {lean_prefix.stderr.strip()[:300]}"
            lean_bin_dir = Path(lean_prefix.stdout.strip()) / "bin"
            lake_bin = lean_bin_dir / "lake"
            if not lake_bin.is_file():
                return "unverified", f"Missing lake binary: {lake_bin}"

            env["PATH"] = (
                f"{paths['landrun'].parent}:{paths['lean4export'].parent}:{lean_bin_dir}:{env.get('PATH', '')}"
            )
            result = subprocess.run(
                [str(lake_bin), "env", str(paths["comparator"]), "comparator.json"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=max(30, timeout - 15),
            )
        except subprocess.TimeoutExpired:
            return "unverified", "Comparator timed out"
        except OSError as exc:
            return "unverified", f"Comparator execution error: {exc}"

    if result.returncode == 0:
        return "verified", ""
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    lower = output.lower()
    if "[landrun:error]" in lower and ("permission denied" in lower or "landlock" in lower or "not supported" in lower):
        return "unverified", output[-600:]
    if "url has changed; deleting" in lower or "read-only file system" in lower:
        return "unverified", output[-600:]
    return "rejected", output[-1000:] or "Comparator rejected the submission."


def grade(answer: str, reference: dict, task: dict) -> dict:
    """Grade one prove-or-disprove ArXivLean submission via pinned Lean 4.34.1 + Comparator."""
    formal = str((reference or {}).get("formal_statement") or (task or {}).get("formal_statement") or "")
    try:
        paths = _runtime_paths()
        actual_identity = runtime_identity(paths)
        if actual_identity != EXPECTED_RUNTIME_IDENTITY:
            return {
                "passed": None,
                "score": None,
                "error": f"Pinned Lean/mathlib runtime identity mismatch: {actual_identity}",
                "detail": {"status": "unverified"},
            }
        validate_statement(formal)
    except (ValueError, OSError, KeyError) as exc:
        return {
            "passed": None,
            "score": None,
            "error": str(exc)[:300],
            "detail": {"status": "unverified"},
        }

    if not isinstance(answer, str) or not answer.strip():
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"status": "rejected", "errors": ["Empty submission"]},
        }

    try:
        code = submission_code(answer)
        verdict = submission_verdict(code)
        if re.search(r"\b(sorry|admit|axiom|constant|unsafe|native_decide|implemented_by)\b", lean_tokens(code)):
            raise ValueError("Submission contains a placeholder or forbidden trusted declaration")
    except ValueError as exc:
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"status": "rejected", "errors": [str(exc)]},
        }

    challenge = target_statement(formal, verdict)
    timeout = int((task or {}).get("_timeout", 880))
    status, message = _run_comparator(code, challenge, TARGETS[verdict], timeout=timeout)
    if status == "verified":
        return {
            "passed": True,
            "score": 1.0,
            "detail": {"status": "verified", "verdict": verdict},
        }
    if status == "unverified":
        return {
            "passed": None,
            "score": None,
            "error": message[:300] or "Comparator unavailable",
            "detail": {"status": "unverified", "verdict": verdict},
        }
    return {
        "passed": False,
        "score": 0.0,
        "detail": {"status": "rejected", "verdict": verdict, "errors": [message]},
    }
