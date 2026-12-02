#!/usr/bin/env python3
"""Run desktop benchmark tasks on the unified platform (one fresh overlay per episode).

Example (on the KVM host):
  python3 scripts/desktop/run_desktop_task.py --env windows --adapter waa \\
      --task notepad/366de66e-cbae-4d72-b042-26390db2b145-WOS.json \\
      --model vision-model --negative-control --out results/acceptance/native-windows-unified

``--task all`` runs every task listed for the adapter in configs/platforms/desktop.json.
Each model episode and each negative control boots its own task overlay on the
read-only layer chain and is torn down afterwards. Only one VM runs at a time.
API keys and desktop paths are read from ``.env`` into memory only; records hold hashes, never
prompts, screenshots, replies or keys.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.core.env import load_env  # noqa: E402
from dynbench.platforms.adapters import adapter_from_config  # noqa: E402
from dynbench.platforms.agent import ModelClient, run_episode  # noqa: E402
from dynbench.platforms.environments import environment_from_config  # noqa: E402

KEY_ENV_BY_HOST = {
    "api.deepseek.com": "DEEPSEEK_API_KEY",
    "api.openai.com": "OPENAI_API_KEY",
    "api.anthropic.com": "ANTHROPIC_API_KEY",
}


def load_model(config_id: str, max_tokens: int) -> ModelClient:
    import tomllib
    models = tomllib.loads((ROOT / ".local/configs/models.providers.local.toml").read_text(encoding="utf-8"))["models"]
    spec = next(m for m in models if m["config_id"] == config_id)
    public = {k: v for k, v in spec.items() if "key" not in k.lower()}
    fingerprint = hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest()
    host = re.sub(r"^https?://", "", spec["url"]).split("/")[0]
    key = os.environ.get(spec.get("api_key_env") or KEY_ENV_BY_HOST.get(host, ""))
    if not key:
        raise SystemExit(f"no API key available for {config_id}")
    extra = {"thinking": {"type": spec["thinking"]}} if spec.get("thinking") else None
    return ModelClient(model=spec["model_name"], base_url=spec["url"], api_key=key, config_id=config_id,
                       config_fingerprint=fingerprint, max_tokens=max_tokens, extra_body=extra)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(ROOT / "configs/platforms/desktop.json"))
    parser.add_argument("--env", required=True)
    parser.add_argument("--adapter", required=True)
    parser.add_argument("--task", required=True, help="task path relative to the adapter task root, or 'all'")
    parser.add_argument("--model", action="append", default=[], help="model config_id (repeatable)")
    parser.add_argument("--negative-control", action="store_true")
    parser.add_argument("--oracle-control", action="store_true",
                        help="also run the harness-authored oracle commands (positive grader control)")
    parser.add_argument("--max-steps", type=int, default=15)
    parser.add_argument("--max-tokens", type=int, default=600)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    if (ROOT / ".env").is_file():
        load_env(ROOT / ".env")   # API keys and the DYNBENCH_IMAGES / DYNBENCH_NATIVE paths

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    adapter = adapter_from_config(config, args.adapter, str(ROOT))
    tasks = config["adapters"][args.adapter]["tasks"] if args.task == "all" else [args.task]
    models = [load_model(cid, args.max_tokens) for cid in args.model]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    summary = []
    for rel in tasks:
        task = adapter.load(rel)
        oracles = config["adapters"][args.adapter].get("oracle", {})
        plans = ([("negative", None)] if args.negative_control else [])
        if args.oracle_control:
            if rel not in oracles:
                raise SystemExit(f"no oracle commands configured for {rel}")
            plans.append(("oracle", None))
        plans += [(m.config_id, m) for m in models]
        for tag, model in plans:
            # task-path hash keeps run ids unique when task ids share a prefix (e.g. two Finder tasks)
            run_id = f"{stamp}-{slug(task.task_id)[:12]}-{hashlib.sha256(rel.encode()).hexdigest()[:6]}-{slug(tag)}"
            env = environment_from_config(config, args.env)
            started = time.time()
            record = run_episode(env, adapter, task, model=model, run_id=run_id, max_steps=args.max_steps,
                                 oracle=oracles.get(rel) if tag == "oracle" else None)
            record["wall_s"] = round(time.time() - started, 1)
            path = out / f"{run_id}.json"
            path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            line = {"task": rel, "mode": record["mode"], "model": tag, "passed": record.get("passed"),
                    "score": (record.get("verifier") or {}).get("score"), "steps": record.get("agent_steps"),
                    "harness_error": record.get("harness_error"), "record": path.name}
            summary.append(line)
            print(json.dumps(line), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
