import subprocess
import sys
import tempfile
from pathlib import Path


def grade(answer, reference, task):
    code = str(answer or "")
    test_src = str(reference.get("tests") or "")
    if not code.strip() or not test_src.strip():
        return {"passed": False, "reason": "empty code or tests"}
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "run_test.py"
        p.write_text(
            code
            + "\n\n"
            + test_src
            + '\n\nif __name__ == "__main__":\n    import unittest\n    unittest.main(verbosity=1)\n',
            encoding="utf-8",
        )
        try:
            done = subprocess.run([sys.executable, str(p)], capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            return {"passed": False, "reason": "timeout"}
        return {"passed": done.returncode == 0, "returncode": done.returncode, "stderr_tail": done.stderr[-300:]}
