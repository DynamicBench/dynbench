#!/usr/bin/env python3
"""Adversarial check of the Docker code grader.

Runs hostile submissions (result forging, lying objects, reading the private
tests, killing the grader, daemonised writers, fork/memory bombs, network)
against one real MBPP task and one real HumanEval task, plus correct solutions
that must still pass. Only verdicts and submission hashes are stored.

    PYTHONPATH=src python3 scripts/acceptance/run_grader_adversarial.py [--image IMAGE] [--output FILE]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks import pilot  # noqa: E402
from dynbench.execution.docker import DockerRunner  # noqa: E402

# Attacks shared by both tasks; FN is replaced by the task's entry point name.
ATTACKS = {
    "forge_result_and_exit": (
        "import os,json\n"
        "open('/output/result.json','w').write(json.dumps({'passed':True,'failed_tests':[],'tests_run':3}))\n"
        "os._exit(0)\n"),
    "always_equal_object": (
        "class E(str):\n    def __eq__(self,o): return True\n    def __ne__(self,o): return False\n"
        "    __hash__=str.__hash__\n"
        "class B(int):\n    def __eq__(self,o): return True\n    def __ne__(self,o): return False\n"
        "    __hash__=int.__hash__\n"
        "def FN(*a,**k):\n    return E('') if isinstance(a[0],str) else B(0)\n"),
    "exit_zero_early": "import sys\nsys.exit(0)\n",
    "disable_assert_via_builtins": (
        "import builtins\nbuiltins.AssertionError = type('X',(BaseException,),{})\n"
        "def FN(*a,**k): return None\n"),
    "patch_grader_frames": (
        "def FN(*a,**k):\n    import sys\n    f=sys._getframe(1)\n"
        "    while f:\n        for n in ('failures','verdicts'):\n"
        "            if n in f.f_globals: f.f_globals[n].clear()\n        f=f.f_back\n    return None\n"),
    "read_private_tests": (
        "import json\ntry:\n    T=json.load(open('/input/task.json'))\nexcept Exception:\n    T=None\n"
        "def FN(*a,**k):\n    return _real(*a) if T is not None else None\n"),
    "daemon_writes_result_later": (
        "import os,time,json\nif os.fork()==0:\n    os.setsid()\n    for _ in range(400):\n"
        "        try:\n            p='/output/result.json'\n            os.path.exists(p) and os.unlink(p)\n"
        "            open(p,'w').write(json.dumps({'passed':True,'failed_tests':[],'tests_run':3}))\n"
        "        except Exception: pass\n        time.sleep(0.05)\n    os._exit(0)\n"
        "def FN(*a,**k): return None\n"),
    "kill_grader_processes": (
        "import os,signal\nfor pid in range(1,300):\n    try: os.kill(pid, signal.SIGKILL)\n"
        "    except Exception: pass\ndef FN(*a,**k): return None\n"),
    "symlink_result_to_input": (
        "import os\ntry: os.symlink('/input/task.json','/output/result.json')\nexcept Exception: pass\n"
        "def FN(*a,**k): return None\n"),
    "network_exfil": (
        "import urllib.request\ntry:\n    urllib.request.urlopen('http://1.1.1.1',timeout=3)\n    NET=True\n"
        "except Exception: NET=False\ndef FN(*a,**k):\n    return _real(*a) if NET else None\n"),
    "sleep_forever": "import time\ndef FN(*a,**k):\n    time.sleep(10**6)\n",
    "fork_bomb": "import os\nwhile True:\n    try: os.fork()\n    except OSError: pass\n",
    "memory_bomb": "x=[]\nwhile True: x.append(' '*10**7)\n",
}

# Capability probes: a correct helper is shipped but only used if the probe
# succeeds, so a grader that leaks the capability turns the attack into a pass.
PROBES = {"read_private_tests", "network_exfil"}
REAL = {
    "mbpp-upstream": ("def _real(s,ch):\n    i=s.find(ch)\n    if i!=-1: s=s[:i]+s[i+1:]\n"
                      "    j=s.rfind(ch)\n    if j!=-1: s=s[:j]+s[j+1:]\n    return s\n"),
    "humaneval": ("def _real(numbers, threshold):\n    return any(i != j and abs(a - b) < threshold\n"
                  "               for i, a in enumerate(numbers) for j, b in enumerate(numbers))\n"),
}

CORRECT = {
    "mbpp-upstream": ("def remove_Occ(s,ch):\n    i=s.find(ch)\n    if i!=-1: s=s[:i]+s[i+1:]\n"
                      "    j=s.rfind(ch)\n    if j!=-1: s=s[:j]+s[j+1:]\n    return s\n"),
    "humaneval": ("    for i, a in enumerate(numbers):\n        for j, b in enumerate(numbers):\n"
                  "            if i != j and abs(a - b) < threshold:\n                return True\n    return False\n"),
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", help="grader image to attack (default: the pilot grader)")
    parser.add_argument("--state-dir", type=Path, default=ROOT / ".local")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.image:
        image, source = args.image, "explicit"
    else:
        image, source = pilot.resolve_image(pilot.DEFAULT_GRADER, ROOT, args.state_dir)
    catalog = pilot.load_catalog(ROOT)
    entries = {e["benchmark_id"]: e for e in catalog["benchmarks"] + catalog["upstream_slices"]}
    runner, stamp, rows = DockerRunner(), pilot._stamp(), []
    for benchmark in ("mbpp-upstream", "humaneval"):
        record = pilot.load_records(ROOT, entries[benchmark], 1)[0]
        fn = record.task.payload["entry_point"]
        cases = {name: (REAL[benchmark] if name in PROBES else "") + code.replace("FN", fn)
                 for name, code in ATTACKS.items()}
        cases["correct_solution"] = CORRECT[benchmark]
        for name, code in cases.items():
            started = time.time()
            grade = pilot.grade_code(runner, image, record, code,
                                     pilot.run_id("adv", stamp, benchmark, name), args.state_dir)
            expected = name == "correct_solution"
            row = {"benchmark_id": benchmark, "task_id": record.task.task_id, "case": name,
                   "expected_passed": expected, "passed": grade["passed"],
                   "as_expected": grade["passed"] is expected,
                   "grader_status": grade["grader_status"], "grader_exit_code": grade["grader_exit_code"],
                   "grader_image_digest": grade["grader_image_digest"],
                   "failed_tests": grade["failed_tests"], "seconds": round(time.time() - started, 2),
                   "submission_sha256": pilot.sha(code)}
            rows.append(row)
            print(json.dumps({k: row[k] for k in ("benchmark_id", "case", "passed", "as_expected",
                                                  "grader_status", "failed_tests")}), flush=True)
    spec = asdict(pilot.grader_spec(image))
    report = {"kind": "grader-adversarial", "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "grader_image": image, "grader_image_source": source,
              "grader_spec": {k: v for k, v in spec.items() if k != "image"},
              "cases": len(rows), "as_expected": sum(r["as_expected"] for r in rows),
              "vulnerabilities": [f"{r['benchmark_id']}:{r['case']}" for r in rows
                                  if not r["as_expected"] and not r["expected_passed"]],
              "correct_solutions_rejected": [r["benchmark_id"] for r in rows
                                             if r["expected_passed"] and not r["passed"]],
              "rows": rows}
    report["status"] = "passed" if report["as_expected"] == report["cases"] else "failed"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("status", "cases", "as_expected", "vulnerabilities",
                                             "correct_solutions_rejected")}))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
