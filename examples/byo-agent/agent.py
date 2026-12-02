"""Example third-party agent for the DynBench harness/v1 protocol.

This stands in for "someone else's agent": it is built from its own
Dockerfile, knows nothing about DynBench internals, and only follows the
contract: read /input/task.json, write /output/result.json (and optionally
/output/trace.jsonl). It calls an OpenAI-compatible chat API through the
proxy given in HTTPS_PROXY. Usage: agent.py --model NAME [--base-url URL]
"""
import argparse
import json
import os
import re
import time
import urllib.request

parser = argparse.ArgumentParser()
parser.add_argument("--model", required=True)
# A gateway run sets OPENAI_BASE_URL and OPENAI_API_KEY (a temporary key) instead.
gateway = "OPENAI_BASE_URL" in os.environ
parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com"))
parser.add_argument("--key-env", default="OPENAI_API_KEY" if gateway else "DEEPSEEK_API_KEY")
parser.add_argument("--max-tokens", type=int, default=4096)
args = parser.parse_args()

task = json.load(open("/input/task.json"))
payload = task["payload"]
if "options" in payload:
    kind = "mcq"
    letters = "ABCDEFGHIJ"
    question = payload["question"] + "\n" + "\n".join(f"{letters[i]}. {o}" for i, o in enumerate(payload["options"]))
    instruction = "Answer the multiple-choice question. Finish with a line 'ANSWER: <letter>'."
elif "question" in payload:
    kind = "math"
    question = payload["question"]
    instruction = "Solve the problem. Finish with a line 'ANSWER: <integer>'."
else:
    kind = "code"
    question = payload["prompt"]
    instruction = ("Write a complete Python solution. Return one ```python code block that defines the function "
                   f"`{payload.get('entry_point', '')}` with any imports it needs.")

body = json.dumps({"model": args.model, "max_tokens": args.max_tokens,
                   "messages": [{"role": "system", "content": instruction},
                                {"role": "user", "content": question}]}).encode()
request = urllib.request.Request(args.base_url.rstrip("/") + "/chat/completions", data=body, headers={
    "Authorization": "Bearer " + os.environ[args.key_env], "Content-Type": "application/json"})
started = time.time()
reply = None
for attempt in range(3):
    try:
        with urllib.request.urlopen(request, timeout=240) as response:
            reply = json.load(response)
        break
    except Exception as error:  # report the class only, never headers
        last_error = type(error).__name__
        time.sleep(2 * (attempt + 1))
result = {"task_id": task["task_id"], "agent": "byo-example/1"}
trace = {"event": "agent_done", "kind": kind, "seconds": round(time.time() - started, 2),
         "reference_present": "reference" in payload}
if reply is None:
    result["error"] = last_error
else:
    text = reply["choices"][0]["message"].get("content") or ""
    trace.update(returned_model=reply.get("model"), finish_reason=reply["choices"][0].get("finish_reason"),
                 usage={k: v for k, v in (reply.get("usage") or {}).items() if isinstance(v, int)})
    if kind == "code":
        blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", text, re.S)
        result["code"] = blocks[-1] if blocks else text
    else:
        found = re.findall(r"ANSWER\s*:\s*\**\s*\$?([A-J]|-?[\d,]+)", text)
        result["answer"] = found[-1].replace(",", "") if found else ""
json.dump(result, open("/output/result.json", "w"))
open("/output/trace.jsonl", "w").write(json.dumps(trace) + "\n")
