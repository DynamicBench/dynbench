"""Build benchmarks/arc-agi-2-upstream/ from the pinned ARC-AGI-2 public evaluation set (Apache-2.0).

    python scripts/data/build_arc_agi_2.py [--proxy http://proxy.example:8080]

Each evaluation task's test inputs become separate DynBench tasks (``<task>-<i>``): the prompt shows the training
pairs and one test input as JSON grids; the reference is that test output. Graded by the composed kind's ``grid``
grader on the ``output`` field of a JSON reply.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

REPO, COMMIT = "https://github.com/arcprize/ARC-AGI-2.git", "f3283f727488ad98fe575ea6a5ac981e4a188e49"
OUT = Path(__file__).resolve().parents[2] / "benchmarks" / "arc-agi-2-upstream"
PROMPT = ("Each example maps an input grid to an output grid by the same hidden rule (cells are colours 0-9).\n"
          "{examples}\nTest input:\n{test}\n\nWork out the rule and apply it to the test input. "
          'End your reply with a JSON object on its own line: {{"output": [[...], ...]}} (the output grid).')


def grid(g) -> str:
    return json.dumps(g, separators=(",", ":"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--proxy")
    args = parser.parse_args()
    env = {**os.environ, **({"HTTPS_PROXY": args.proxy, "HTTP_PROXY": args.proxy} if args.proxy else {})}
    with tempfile.TemporaryDirectory() as tmp:
        for cmd in (["init", "-q"], ["remote", "add", "origin", REPO], ["fetch", "-q", "--depth", "1", "origin", COMMIT],
                    ["checkout", "-q", "FETCH_HEAD"]):
            subprocess.run(["git", "-C", tmp, *cmd], check=True, env=env)
        files = sorted((Path(tmp) / "data" / "evaluation").glob("*.json"))
        rows = []
        for path in files:
            task = json.loads(path.read_text())
            examples = "\n".join(f"Example {i + 1}\nInput:\n{grid(p['input'])}\nOutput:\n{grid(p['output'])}\n"
                                 for i, p in enumerate(task["train"]))
            for i, test in enumerate(task["test"]):
                rows.append({"task_id": f"arc-agi-2:{path.stem}-{i}",
                             "payload": {"question": PROMPT.format(examples=examples, test=grid(test["input"]))},
                             "reference": {"answer": test["output"]}})
        license_text = (Path(tmp) / "LICENSE").read_text()
    OUT.mkdir(parents=True, exist_ok=True)
    tasks = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
    (OUT / "tasks.jsonl").write_text(tasks)
    source = {"benchmark_id": "arc-agi-2-upstream", "repository": REPO.removesuffix(".git"), "revision": COMMIT,
              "path": "data/evaluation", "license": "Apache-2.0",
              "license_sha256": hashlib.sha256(license_text.encode()).hexdigest(),
              "selection": {"rule": "every test input of every public evaluation task, one DynBench task each",
                            "upstream_tasks": len(files), "rows": len(rows), "dropped": 0},
              "built_by": "scripts/data/build_arc_agi_2.py",
              "tasks_sha256": hashlib.sha256(tasks.encode()).hexdigest()}
    (OUT / "source.json").write_text(json.dumps(source, indent=2) + "\n")
    print(json.dumps(source["selection"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
