"""CI merge gate: certify every benchmark this branch adds or changes (see dynbench.benchmarks.gate).

    python scripts/ci/certify_changed.py --base origin/main      # benchmarks touched since the merge base
    python scripts/ci/certify_changed.py --ids music-reasoning-upstream

Runs no models and needs no keys. Exits 1 when a benchmark fails the offline checks or lacks a current
certify record in configs/benchmarks/certified/<id>.json.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks.gate import run  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main", help="git ref to diff against (merge base with HEAD)")
    parser.add_argument("--ids", nargs="+", help="check these benchmarks instead of the changed ones")
    parser.add_argument("--state-dir", type=Path, help="where hash-only kinds cache upstream files")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        report = run(ROOT, args.state_dir or Path(tmp), base=args.base, ids=args.ids)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if not report["benchmarks"]:
        print("no benchmark changes", file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
