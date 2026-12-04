"""Offline interactive Lean 4.34.1 + Mathlib tool environment for ``arxivlean-upstream``.

Aligned with MathArena ArXivLean (``eth-sri/matharena``), this environment exposes a fast,
completely offline (``--network none --read-only``) ``check_lean`` tool inside the pinned
Lean 4.34.1 + Mathlib container (``/opt/lean-runtime``). Models can iteratively compile
helper lemmas, inspect tactic goals, and verify their prove-or-disprove submission before
delivering their final ```lean``` code block to the official Comparator anti-cheating grader.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

LEAN_VERSION = "4.34.1"
TOOLCHAIN = f"leanprover/lean4:v{LEAN_VERSION}"
TARGETS = {"prove": "arxivlean_proof", "disprove": "arxivlean_disproof"}
FORBIDDEN_RE = re.compile(r"\b(sorry|admit|axiom|constant|unsafe|native_decide|implemented_by)\b")
EXPECTED_RUNTIME_IDENTITY = {
    "toolchain": TOOLCHAIN,
    "mathlib_revision": "d13f23b723b8a846827a245b89c10fc7d3f11612",
    "manifest_sha256": "9cdb0207e7a4904227af35eef1ddf5186f80cd1deef409fee3f6e0bfc8d07bfd",
    "lakefile_sha256": "50e05b964813ec231b946f589e6b07de7a9ff89d18c80cb3933eebc0dc9cf516",
}
WORK_DIR = Path("/tmp/arxivlean-env")
DEFAULT_TIMEOUT_S = 90
MIN_TIMEOUT_S = 10
MAX_TIMEOUT_S = 120
MAX_OUTPUT_CHARS = 12000


def lean_tokens(code: str) -> str:
    """Mask Lean comments and string literals for structural readiness checks."""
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
    return "".join(result)


def strip_markdown_fences(code: str) -> str:
    """Strip a single wrapping markdown ```lean ... ``` fence if a model includes one."""
    text = code.strip()
    m = re.fullmatch(r"```(?:lean4?|lean)?\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
    return m.group(1) if m else code


def normalize_lean_source(raw_code: str) -> tuple[str, bool]:
    """Return (source_to_compile, auto_imported_mathlib)."""
    code = strip_markdown_fences(raw_code)
    masked = lean_tokens(code)
    has_import = bool(re.search(r"(?m)^\s*import\s+", masked))
    if not has_import:
        return f"import Mathlib\n\n{code.rstrip()}\n", True
    return f"{code.rstrip()}\n", False


def readiness_summary(raw_code: str) -> str:
    """Inspect structural submission readiness without replacing the final Comparator grader."""
    code = strip_markdown_fences(raw_code)
    masked = lean_tokens(code)
    forbidden = sorted(set(FORBIDDEN_RE.findall(masked)))
    choices = [
        verdict
        for verdict, name in TARGETS.items()
        for _ in re.finditer(rf"(?m)^\s*theorem\s+{name}\s*:", masked)
    ]
    has_conjecture = bool(re.search(r"\bdef\s+arxivleanConjecture\s*:\s*Prop\s*:=", masked))
    parts: list[str] = []
    if len(choices) == 1:
        v = choices[0]
        parts.append(f"verdict={v} ({TARGETS[v]})")
    elif len(choices) == 0:
        parts.append("verdict=MISSING (declare exactly one of `theorem arxivlean_proof : arxivleanConjecture` or `theorem arxivlean_disproof : Not arxivleanConjecture` in your final submission)")
    else:
        parts.append("verdict=MULTIPLE (declare ONLY ONE of arxivlean_proof or arxivlean_disproof)")
    if not has_conjecture:
        parts.append("arxivleanConjecture=MISSING (include the unchanged frozen definitions in your final submission)")
    if forbidden:
        parts.append(f"forbidden_tokens={','.join(forbidden)} (must remove before final submission)")
    else:
        parts.append("forbidden_tokens=none")
    return "; ".join(parts)


def _runtime_project() -> Path:
    root = Path(os.environ.get("MATHARENA_LEAN_RUNTIME_ROOT", "/opt/lean-runtime")).resolve()
    return root / "external" / "comparator_project"


def verify_runtime_identity(project: Path) -> dict[str, str]:
    toolchain = (project / "lean-toolchain").read_text(encoding="utf-8").strip()
    manifest_bytes = (project / "lake-manifest.json").read_bytes()
    lakefile_bytes = (project / "lakefile.lean").read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    mathlib = [p for p in manifest.get("packages", []) if p.get("name") == "mathlib"]
    if toolchain != TOOLCHAIN or len(mathlib) != 1:
        raise RuntimeError(f"ArXivLean runtime must pin Lean {LEAN_VERSION} and mathlib")
    identity = {
        "toolchain": toolchain,
        "mathlib_revision": str(mathlib[0].get("rev", "")),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "lakefile_sha256": hashlib.sha256(lakefile_bytes).hexdigest(),
    }
    if identity != EXPECTED_RUNTIME_IDENTITY:
        raise RuntimeError(f"Pinned Lean/mathlib runtime identity mismatch: {identity}")
    return identity


def _truncate_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - 64
    return f"{text[:head]}\n... [truncated {len(text) - limit} chars] ...\n{text[-tail:]}"


class Environment:
    def __init__(self, task: dict):
        self._task = task or {}
        project = _runtime_project()
        self._identity = verify_runtime_identity(project)

        self._work_dir = Path(os.environ.get("ARXIVLEAN_ENV_WORKDIR", str(WORK_DIR)))
        if self._work_dir.exists():
            shutil.rmtree(self._work_dir)
        self._work_dir.mkdir(parents=True, exist_ok=True)

        home_dir = Path(os.environ.get("HOME", "/tmp"))
        gitconfig = home_dir / ".gitconfig"
        if not gitconfig.exists():
            try:
                gitconfig.write_text("[safe]\n\tdirectory = *\n", encoding="utf-8")
            except OSError:
                pass

        for fname in ("lean-toolchain", "lakefile.lean", "lake-manifest.json"):
            shutil.copy2(project / fname, self._work_dir / fname)
        work_lake = self._work_dir / ".lake"
        work_lake.mkdir(exist_ok=True)
        shared_packages = project / ".lake" / "packages"
        if shared_packages.exists():
            os.symlink(shared_packages, work_lake / "packages", target_is_directory=True)
        prebuilt_config = project / ".lake" / "config"
        if prebuilt_config.is_dir():
            shutil.copytree(prebuilt_config, work_lake / "config")
        prebuilt_lakefile_olean = project / ".lake" / "lakefile.olean"
        if prebuilt_lakefile_olean.is_file():
            shutil.copy2(prebuilt_lakefile_olean, work_lake / "lakefile.olean")

        env = os.environ.copy()
        prefix_proc = subprocess.run(
            ["lean", "--print-prefix"],
            cwd=self._work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if prefix_proc.returncode != 0:
            raise RuntimeError(f"Could not resolve Lean toolchain: {prefix_proc.stderr.strip()[:300]}")
        lean_bin_dir = Path(prefix_proc.stdout.strip()) / "bin"
        self._lean_bin = str(lean_bin_dir / "lean")
        lake_bin = str(lean_bin_dir / "lake")
        env["PATH"] = f"{lean_bin_dir}:{env.get('PATH', '')}"

        # Resolve LEAN_PATH once at episode startup so every check_lean call invokes `lean` directly (~6s).
        lp_proc = subprocess.run(
            [lake_bin, "env", "printenv", "LEAN_PATH"],
            cwd=self._work_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if lp_proc.returncode != 0 or not lp_proc.stdout.strip():
            raise RuntimeError(f"Failed to resolve LEAN_PATH via lake env: {lp_proc.stderr.strip()[:300]}")
        env["LEAN_PATH"] = lp_proc.stdout.strip()
        self._lean_env = env

        self.tools: list[dict] = [
            {
                "name": "check_lean",
                "description": (
                    "Compile and type-check Lean 4.34.1 + Mathlib code offline in the exact ArXivLean "
                    "grading toolchain (leanprover/lean4:v4.34.1 + mathlib4 d13f23b7). Returns compiler "
                    "exit status, errors, warnings, #check/#print output, tactic goals, and submission "
                    "readiness checks (verdict theorem and forbidden token scan)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "code": {
                            "type": "string",
                            "description": (
                                "Lean 4.34.1 source code to compile and verify. Include `import Mathlib` at "
                                "the top (prepended automatically if omitted)."
                            ),
                        },
                        "timeout_s": {
                            "type": "integer",
                            "description": "Optional per-check compile timeout in seconds (10-120, default 90).",
                        },
                    },
                    "required": ["code"],
                },
            }
        ]

        self._calls_made = 0
        self._ok_count = 0
        self._last_status = "none"

    def call(self, name: str, arguments: dict) -> str:
        if name != "check_lean":
            raise ValueError(f"unknown tool {name!r}; available: ['check_lean']")
        args = arguments or {}
        raw_code = args.get("code")
        if not isinstance(raw_code, str) or not raw_code.strip():
            raise ValueError("`code` must be a non-empty Lean 4 source string")
        raw_timeout = args.get("timeout_s", DEFAULT_TIMEOUT_S)
        try:
            timeout_s = max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, int(raw_timeout)))
        except (TypeError, ValueError):
            timeout_s = DEFAULT_TIMEOUT_S

        self._calls_made += 1
        source, auto_imported = normalize_lean_source(raw_code)
        readiness = readiness_summary(raw_code)
        lean_file = self._work_dir / "Check.lean"
        lean_file.write_text(source, encoding="utf-8")

        started = time.monotonic()
        proc = subprocess.Popen(
            [self._lean_bin, str(lean_file)],
            cwd=self._work_dir,
            env=self._lean_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
            elapsed = time.monotonic() - started
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            stdout, stderr = proc.communicate()
            elapsed = time.monotonic() - started
            self._last_status = "timeout"
            combined = "\n".join(p for p in (stdout, stderr) if p).strip()
            lines = [
                f"STATUS: TIMEOUT (exceeded {timeout_s}s after {elapsed:.1f}s; call #{self._calls_made})",
                f"READINESS: {readiness}",
            ]
            if combined:
                lines.append("PARTIAL OUTPUT:\n" + _truncate_output(combined))
            if self._calls_made >= 15:
                lines.append("NOTE: You are nearing the turn limit; prepare and output your final ```lean``` submission soon.")
            return "\n".join(lines)

        combined = "\n".join(p for p in (stdout, stderr) if p).strip()
        if rc == 0:
            self._ok_count += 1
            self._last_status = "ok"
            header = f"STATUS: OK (compiled cleanly in {elapsed:.1f}s with Lean {LEAN_VERSION} + Mathlib; call #{self._calls_made})"
        else:
            self._last_status = f"error:{rc}"
            header = f"STATUS: ERROR (exit code {rc} in {elapsed:.1f}s; call #{self._calls_made})"

        lines = [header, f"READINESS: {readiness}"]
        if auto_imported:
            lines.append("NOTE: Prepended `import Mathlib` (+2 line offset).")
        if combined:
            lines.append("COMPILER OUTPUT:\n" + _truncate_output(combined))
        elif rc == 0:
            lines.append("COMPILER OUTPUT: (no errors or warnings)")
        if self._calls_made >= 15:
            lines.append("NOTE: You are nearing the turn limit; once ready, stop calling tools and output your final single ```lean``` code block.")
        return "\n".join(lines)

    def state(self) -> dict:
        return {
            "calls_made": self._calls_made,
            "compiled_ok_count": self._ok_count,
            "last_status": self._last_status,
            "toolchain": TOOLCHAIN,
        }
