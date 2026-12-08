"""LaTeX final answers (MATH-style), graded by the reference string equivalence.

Port of hendrycks/math ``modeling/math_equivalence.py`` at commit
985bdc1696e88e8643f081a0ff4719da39f2ae2a (MIT): both sides go through the same
normalisation and must then be equal. Like the original it is deliberately
conservative; it never evaluates expressions.

One addition to the upstream rules: a plain number with thousands separators
(``11,\\! 111,\\! 100`` or ``1{,}000`` in the reference, ``11111100`` from the
model) loses its commas, since upstream compares MATH's own answers to each other and never meets
the ungrouped form. Lists such as ``1,2,3`` do not match the pattern and keep them.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess

from ..base import TaskKind, register, sha

logger = logging.getLogger(__name__)


def _fix_fracs(s: str) -> str:
    head, *rest = s.split("\\frac")
    out = head
    for sub in rest:
        out += "\\frac"
        if sub[:1] == "{":
            out += sub
        elif len(sub) < 2:
            return s
        elif sub[1] != "{":
            out += "{" + sub[0] + "}{" + sub[1] + "}" + sub[2:]
        else:
            out += "{" + sub[0] + "}" + sub[1:]
    return out


def _fix_a_slash_b(s: str) -> str:
    parts = s.split("/")
    if len(parts) == 2 and all(re.fullmatch(r"[+-]?\d+", p) for p in parts) and s == f"{int(parts[0])}/{int(parts[1])}":
        return "\\frac{" + str(int(parts[0])) + "}{" + str(int(parts[1])) + "}"
    return s


def _fix_sqrt(s: str) -> str:
    head, *rest = s.split("\\sqrt")
    return head + "".join("\\sqrt" + (p if p[:1] == "{" else "{" + p[:1] + "}" + p[1:]) for p in rest)


_FACTORIAL_POWER = re.compile(r"(?<![\w)}!])(\d+|[A-Za-z])!\^")


def factorial_powers(s: str) -> str:
    """``n!^{k}`` written as ``(n!)^{k}``: the factorial binds tighter than the power (2014!^{2014} = (2014!)^{2014}).

    Without it the string rules miss the parenthesised form and math-verify reads ``n!^k`` as ``(n^k)!``.
    """
    return _FACTORIAL_POWER.sub(r"(\1!)^", s)


_HEDGE = re.compile(r"\\text\{\s*(?:or|and|either|nor)\s*\}|\\(?:lor|vee)\b|(?<![a-z])(?:or|either)(?![a-z])|或|还是|或者",
                    re.I)


def hedged(answer: str) -> bool:
    """An answer offering alternatives ("1 \\text{ or } 42", "1 或 42", "x \\lor y"): never a match for one gold.

    The unit rule below drops everything after ``\\text{ ``, and math-verify may pick one side, so a hedge would
    otherwise pass whenever its first alternative is right.
    """
    return bool(_HEDGE.search(answer))


def strip_latex(s: str) -> str:
    for old, new in (("\n", ""), ("\\!", ""), ("\\\\", "\\"), ("tfrac", "frac"), ("dfrac", "frac"),
                     ("\\left", ""), ("\\right", ""), ("^{\\circ}", ""), ("^\\circ", ""), ("\\$", "")):
        s = s.replace(old, new)
    if "\\text{ " in s:  # units on the right
        units = s.split("\\text{ ")
        if len(units) != 2:
            raise ValueError("ambiguous units")
        s = units[0]
    s = s.replace("\\%", "").replace(" .", " 0.").replace("{.", "{0.")
    if not s:
        return s
    if s[0] == ".":
        s = "0" + s
    sides = s.split("=")
    if len(sides) == 2 and len(sides[0]) <= 2:
        s = sides[1]
    s = factorial_powers(_fix_fracs(_fix_sqrt(s).replace(" ", "")))
    if s == "0.5":
        s = "\\frac{1}{2}"
    if re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?", s.replace("{,}", ",")):
        s = s.replace("{,}", "").replace(",", "")
    return _fix_a_slash_b(s)


def latex_equal(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return False
    try:
        return strip_latex(a) == strip_latex(b)
    except (ValueError, IndexError):
        return a == b


MATH_VERIFY = "math-verify==0.9.0"
SYMBOLIC_TIMEOUT = 30
_SYMBOLIC_LOOP = r"""
import json, sys
from math_verify import parse, verify
import sympy

for line in sys.stdin:
    if not line.strip():
        continue
    try:
        gold, answer = json.loads(line)
        g, a = parse("$" + gold + "$", parsing_timeout=None), parse("$" + answer + "$", parsing_timeout=None)
        ok = bool(g) and bool(a) and verify(g, a, timeout_seconds=None)
        if ok:
            # math-verify compares numbers with an absolute tolerance, so 1/(20!)^3 and 9/(20!)^3 "match". Two numeric
            # values must also agree to a relative 1e-9 (evaluated at 30 digits, which handles huge and tiny magnitudes).
            try:
                gv, av = sympy.N(g[0], 30), sympy.N(a[0], 30)
                if gv.is_number and av.is_number and gv != 0:
                    ok = bool(sympy.Abs(av - gv) / sympy.Abs(gv) < sympy.Float("1e-9"))
            except Exception:
                pass
        print(json.dumps({"ok": bool(ok)}), flush=True)
    except Exception:
        print(json.dumps({"ok": None}), flush=True)
"""


class _SymbolicWorker:
    """Persistent subprocess for math-verify so sympy is imported once, while keeping per-call hard timeouts."""

    def __init__(self):
        import atexit
        import threading
        self._lock = threading.Lock()
        self._proc = None
        self._stderr_chunks: list[str] = []
        self._stderr_thread = None
        atexit.register(self.close)

    def _drain_stderr(self, pipe, chunks: list[str]):
        try:
            for chunk in iter(lambda: pipe.read(4096), ""):
                if sum(len(c) for c in chunks) < 16384:
                    chunks.append(chunk)
        except (OSError, ValueError) as exc:
            logger.debug("symbolic worker stderr drain stopped: %s", exc)

    def _start(self):
        import sys
        import threading
        if self._proc is None or self._proc.poll() is not None:
            self.close()
            self._stderr_chunks = []
            self._proc = subprocess.Popen(
                [sys.executable, "-u", "-c", _SYMBOLIC_LOOP],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self._stderr_thread = threading.Thread(target=self._drain_stderr, args=(self._proc.stderr, self._stderr_chunks), daemon=True)
            self._stderr_thread.start()
        return self._proc

    def close(self):
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except (OSError, subprocess.SubprocessError) as exc:
                    logger.debug("symbolic worker kill/wait failed: %s", exc)
            else:
                try:
                    proc.wait(timeout=1)
                except (OSError, subprocess.SubprocessError) as exc:
                    logger.debug("symbolic worker reap failed: %s", exc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError as exc:
                        logger.debug("symbolic worker stream close failed: %s", exc)

    def check(self, gold: str, answer: str) -> bool | None:
        import select
        with self._lock:
            proc = self._start()
            try:
                proc.stdin.write(json.dumps([gold, answer]) + "\n")
                proc.stdin.flush()
            except OSError:
                self.close()
                return None
            ready, _, _ = select.select([proc.stdout], [], [], SYMBOLIC_TIMEOUT)
            if not ready:
                self.close()
                return None
            line = proc.stdout.readline()
            if not line:
                t = self._stderr_thread
                if t is not None:
                    t.join(timeout=1.0)
                err = "".join(self._stderr_chunks)
                self.close()
                if "No module named 'math_verify'" in err:
                    raise RuntimeError(f"the math-expr grader needs {MATH_VERIFY} (pip install 'dynbench[data]')")
                return None
            try:
                return json.loads(line.strip()).get("ok")
            except ValueError:
                self.close()
                return None


_WORKER = _SymbolicWorker()


def symbolic_equal(gold: str, answer: str) -> bool | None:
    """math-verify's symbolic / numeric equivalence in a subprocess with a hard timeout (None: could not decide).

    Runs only when the string rules say "different": equivalent forms such as 50(1-1/(2^101-1)) and
    100(2^100-1)/(2^101-1) are otherwise false negatives, which would wrongly enter SOTA-Fail.
    """
    return _WORKER.check(factorial_powers(gold), factorial_powers(answer))


def last_boxed(text: str) -> str | None:
    """Content of the last ``\\boxed{...}`` / ``\\fbox{...}`` (balanced braces) or ``\\boxed x``."""
    start = max(text.rfind("\\boxed"), text.rfind("\\fbox"))
    if start < 0:
        return None
    tail = text[start:]
    if tail.startswith("\\boxed "):
        return tail[len("\\boxed "):].split("$")[0].strip() or None
    open_at = tail.find("{")
    if open_at < 0:
        return None
    depth = 0
    for i, ch in enumerate(tail[open_at:], open_at):
        depth += (ch == "{") - (ch == "}")
        if depth == 0:
            return tail[open_at + 1:i]
    return None


def _unwrap_math(s: str) -> str:
    """Drop one pair of surrounding math delimiters: ``$...$``, ``\\(...\\)`` or ``\\[...\\]``."""
    s = s.strip().rstrip(".").strip()
    for left, right in (("\\(", "\\)"), ("\\[", "\\]")):
        if s.startswith(left) and s.endswith(right):
            return s[len(left):-len(right)].strip()
    return s.strip("$").strip()


def extract_latex(text: str) -> str | None:
    """The answer on the last ``FINAL:`` line (boxed or bare), else the last ``\\boxed{}``."""
    lines = re.findall(r"^[\s*]*FINAL\s*:(.*)$", text, re.I | re.M)
    if lines:
        line = lines[-1].strip().strip("*").strip()
        boxed = last_boxed(line)
        answer = boxed if boxed is not None else _unwrap_math(line).rstrip(".").strip()
        return answer or None
    return last_boxed(text)


@register
class MathExpression(TaskKind):
    name = "math-expr"
    # v3: v2's string rules, then math-verify symbolic equivalence when they say "different".
    grader_id = "rule/math-equivalence/v5"
    environment = "none"
    prompt_template = ("Solve this problem. End with exactly one line: FINAL: <answer>, with the answer in LaTeX "
                       "and no dollar signs.\n{question}")

    def question(self, payload: dict) -> str:
        return payload["question"]

    def grade(self, ctx, entry, record, text, *, model=None) -> dict:
        answer = extract_latex(text)
        gold = record.reference["answer"]
        question = str(record.task.payload.get("question", "")) if getattr(record.task, "payload", None) else ""
        # The MATH convention ignores a percent sign ("10\\%" = "10") because those questions ask for a percent.
        # Elsewhere a percent answer to a plain number is a different value (ArXivMath audit: "1%" for gold 1).
        stray_percent = (answer and "%" in answer and "%" not in gold
                         and not re.search(r"percent|%", question, re.I))
        if answer and ((hedged(answer) and not hedged(gold)) or stray_percent):
            return {"extraction_status": "ok", "answer_extracted_sha256": sha(answer),
                    "equivalence": "percent" if stray_percent else "hedged", "passed": False,
                    **({"answer_extracted": answer} if ctx is not None and ctx.options.get("keep_answers") else {})}
        by_rules = latex_equal(answer, gold)
        symbolic = symbolic_equal(gold, answer) if answer and not by_rules else None
        return {"extraction_status": "ok" if answer else "no_final_answer",
                "answer_extracted_sha256": sha(answer) if answer else None,
                "equivalence": "string" if by_rules else "symbolic" if symbolic else
                               ("undecided" if answer and symbolic is None else None),
                "passed": by_rules or bool(symbolic),
                # Opt-in, local journals only (exports are whitelisted): lets a reviewer check a candidate's grading.
                **({"answer_extracted": answer} if ctx is not None and ctx.options.get("keep_answers") else {})}

    def controls(self, ctx, entry, records) -> list[dict]:
        rows = []
        for record in records:
            gold = record.reference["answer"]
            cases = [("gold_answer", f"FINAL: {gold}", True), ("gold_boxed", f"The answer is $\\boxed{{{gold}}}$.", True),
                     ("gold_inline_math", f"FINAL: \\({gold}\\)", True),
                     ("wrong_answer", f"FINAL: {gold}9", False), ("no_final_line", "I am not sure.", False),
                     # A hedge whose first alternative is the gold must still fail (IMO-AnswerBench, ArXivMath audits).
                     ("hedged_text_or", f"FINAL: {gold} \\text{{ or }} {gold}9", False),
                     ("hedged_plain_or", f"FINAL: {gold} or {gold}9", False)]
            if "%" not in gold and not re.search(r"percent|%", str(record.task.payload.get("question", "")), re.I):
                cases.append(("stray_percent", f"FINAL: {gold}\\%", False))
            if record.reference.get("solution"):
                # The upstream worked solution ends in \boxed{answer}: extraction and normalisation must agree with it.
                cases.append(("upstream_solution", record.reference["solution"], True))
            for control, text, expected in cases:
                observed = self.grade(ctx, entry, record, text)["passed"]
                rows.append({"control": control, "task_id": record.task.task_id, "expected_pass": expected,
                             "observed_pass": observed, "ok": observed is expected})
        return rows
