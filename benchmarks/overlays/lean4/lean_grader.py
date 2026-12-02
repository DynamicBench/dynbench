"""Reusable anti-cheat Lean 4 proof verifier for DynBench ``composed`` (``script`` grader) benchmarks.

Used with ``benchmarks/overlays/lean4`` (or any Mathlib-extended overlay built FROM it):

1. Extracts Lean code from fenced blocks (or raw Lean text).
2. Enforces static anti-cheat checks BEFORE running the kernel:
   - Rejects forbidden proof-skipping / soundness-breaking tokens (``sorry``, ``admit``,
     ``axiom``, ``unsafe``, ``implemented_by``, ``extern``, ``native_decide`` unless opted in).
   - Verifies that when ``reference.theorem_header`` is provided, the candidate proof does not
     silently alter the theorem statement signature.
3. Compiles the proof offline via ``lake env lean`` (if a Lake workspace exists) or ``lean`` with
   strict timeout and ``--network none`` container isolation.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sorry", re.compile(r"\bsorry\b")),
    ("admit", re.compile(r"\badmit\b")),
    ("axiom", re.compile(r"(?m)^\s*(?:private\s+|protected\s+)?axiom\b")),
    ("unsafe", re.compile(r"\bunsafe\b")),
    ("implemented_by", re.compile(r"\bimplemented_by\b")),
    ("extern", re.compile(r"@\[[^\]]*\bextern\b")),
    ("native_decide", re.compile(r"\bnative_decide\b")),
    ("debug_skip", re.compile(r"set_option\s+debug\.skipKernelTC\s+true")),
)


def strip_lean_comments(code: str, *, blank_strings: bool = False) -> str:
    """Remove Lean line comments (``-- ...``) and nested block comments (``/- ... -/``), respecting string & char literals."""
    out: list[str] = []
    i, n, depth = 0, len(code), 0
    in_str = False
    while i < n:
        ch = code[i]
        if depth == 0 and in_str:
            if ch == "\\" and i + 1 < n:
                out.append("  " if blank_strings else code[i : i + 2])
                i += 2
                continue
            if ch == '"':
                in_str = False
                out.append('"')
                i += 1
                continue
            out.append("\n" if ch == "\n" else (" " if blank_strings else ch))
            i += 1
            continue
        # Handle Lean char literals such as '"' or '\'' so they never desync string tracking
        if depth == 0 and ch == "'" and i + 2 < n:
            if code[i + 1] == "\\" and i + 3 < n and code[i + 3] == "'":
                out.append("'  '" if blank_strings else code[i : i + 4])
                i += 4
                continue
            if code[i + 1] != "'" and code[i + 2] == "'":
                out.append("' '" if blank_strings else code[i : i + 3])
                i += 3
                continue
        if depth == 0 and ch == '"':
            in_str = True
            out.append('"')
            i += 1
        elif depth == 0 and code[i : i + 2] == "--":
            nl = code.find("\n", i)
            if nl == -1:
                break
            out.append("\n")
            i = nl + 1
        elif code[i : i + 2] == "/-":
            depth += 1
            i += 2
        elif depth > 0 and code[i : i + 2] == "-/":
            depth -= 1
            i += 2
        elif depth == 0:
            out.append(ch)
            i += 1
        else:
            if ch == "\n":
                out.append("\n")
            i += 1
    return "".join(out)


def extract_lean_code(text: str) -> str:
    """Return the last fenced ``lean`` / ``lean4`` code block if present, else stripped raw text."""
    blocks = re.findall(r"```(?:lean4?|)\s*\n(.*?)```", text, flags=re.S | re.I)
    return (blocks[-1] if blocks else text).strip()


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def static_audit(code: str, *, theorem_header: str | None = None, allow_native_decide: bool = False) -> list[str]:
    """Static soundness & statement-preservation audit (runs before invoking Lean kernel)."""
    stripped = strip_lean_comments(code, blank_strings=True)
    violations: list[str] = []
    if not stripped.strip():
        return ["empty_proof"]
    for label, pattern in FORBIDDEN_PATTERNS:
        if label == "native_decide" and allow_native_decide:
            continue
        if pattern.search(stripped):
            violations.append(f"forbidden:{label}")
    if theorem_header:
        norm_hdr = _normalize_ws(strip_lean_comments(theorem_header, blank_strings=True))
        norm_code = _normalize_ws(stripped)
        if norm_hdr and norm_hdr not in norm_code:
            violations.append("theorem_header_mismatch")
    return violations


ALLOWED_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
_AXIOMS_LINE = re.compile(r"depends on axioms:\s*\[([^\]]*)\]")


def check_axioms_output(output: str, *, allow_native_decide: bool = False) -> list[str]:
    """Parse ``#print axioms <thm>`` output and return any non-standard / soundness-breaking axioms."""
    allowed = set(ALLOWED_AXIOMS)
    if allow_native_decide:
        allowed.update({"Lean.ofReduceBool", "Lean.trustCompiler"})
    bad: list[str] = []
    for m in _AXIOMS_LINE.finditer(output):
        for raw in m.group(1).split(","):
            ax = raw.strip()
            if ax and ax not in allowed:
                bad.append(ax)
    return sorted(set(bad))


def compose_source(answer_code: str, reference: dict) -> str:
    """Combine optional ``header`` + ``theorem_header`` with candidate proof (plus ``#print axioms`` audit)."""
    header = (reference.get("header") or "").strip()
    theorem_header = (reference.get("theorem_header") or "").strip()
    theorem_name = (reference.get("theorem_name") or "").strip()
    mode = reference.get("mode", "full")  # "full" (candidate includes theorem) | "tactic" (body only)
    parts: list[str] = []
    if header and header not in answer_code:
        parts.append(header)
    if mode == "tactic" and theorem_header:
        parts.append(theorem_header + "\n" + answer_code)
    else:
        parts.append(answer_code)
    if theorem_name:
        parts.append(f"#print axioms {theorem_name}")
    return "\n\n".join(parts).strip() + "\n"


def grade(answer: str, reference: dict, task: dict | None = None) -> dict:
    """Entry point matching DynBench ``composed`` ``script`` grader signature."""
    code = extract_lean_code(answer or "")
    theorem_header = reference.get("theorem_header")
    check_header = theorem_header if reference.get("mode", "full") == "full" else None
    violations = static_audit(
        code,
        theorem_header=check_header,
        allow_native_decide=bool(reference.get("allow_native_decide")),
    )
    if violations:
        return {"passed": False, "score": 0.0, "detail": {"stage": "static_audit", "violations": violations}}

    source = compose_source(code, reference)
    timeout = int(reference.get("timeout_sec") or 60)
    lake_dir = reference.get("lake_dir") or os.environ.get("DYNBENCH_LEAN_LAKE_DIR")

    with tempfile.TemporaryDirectory(prefix="dynbench-lean-") as tmp:
        proof_file = Path(tmp) / "Submission.lean"
        proof_file.write_text(source, encoding="utf-8")
        cmd = (["lake", "env", "lean", str(proof_file)] if lake_dir and Path(lake_dir).is_dir()
               else ["lean", str(proof_file)])
        try:
            done = subprocess.run(
                cmd,
                cwd=lake_dir if (lake_dir and Path(lake_dir).is_dir()) else tmp,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError:
            return {"passed": None, "error": "lean binary not found in container/environment"}
        except subprocess.TimeoutExpired:
            return {"passed": False, "score": 0.0, "detail": {"stage": "lean_kernel", "timeout_sec": timeout}}

    out = ((done.stdout or "") + "\n" + (done.stderr or "")).strip()
    bad_axioms = check_axioms_output(out, allow_native_decide=bool(reference.get("allow_native_decide")))
    # Reject even if Lean warns about declaration uses 'sorry' or depends on non-standard axioms
    if done.returncode == 0 and "uses 'sorry'" not in out and not bad_axioms:
        return {"passed": True, "score": 1.0, "detail": {"stage": "lean_kernel", "exit_code": 0}}
    return {
        "passed": False,
        "score": 0.0,
        "detail": {
            "stage": "lean_kernel",
            "exit_code": done.returncode,
            **({"bad_axioms": bad_axioms} if bad_axioms else {}),
            "output_tail": out[-600:],
        },
    }
