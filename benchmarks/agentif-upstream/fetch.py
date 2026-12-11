"""On-demand upstream fetcher for agentif-upstream (THU-KEG/AgentIF, 707 tasks, CC-BY-NC-4.0).

Invoked by ``dynbench data pull --select agentif-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/agentif-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id agentif-upstream [--limit N]

Fetches ``eval.json`` directly from pinned Hugging Face revision
``THU-KEG/AgentIF@12b1a83628d5de6947cb1a3ed5877e609e503f3e``, verifies its SHA-256, and
materializes all 707 agentic instruction-following tasks into gitignored
``data/benchmarks/agentif-upstream/tasks.jsonl`` (zero raw CC-BY-NC-4.0 text committed to git):

- ``payload.messages``: all prior system/user/assistant turns (``input[:-1]``)
- ``payload.question``: the final user turn (``input[-1]["content"]``)
- ``payload.conversation_context``: formatted, bounded transcript of ``payload.messages``
  (system prompt + multi-turn user/assistant history) passed to the LLM judge
- ``reference.constraints``: full structured official per-task constraint specs
  (``{index, type, dimension, constraint_type, is_meta, desc, condition_desc, llm_condition,
  llm_prompt, condition_code, code}``) with zero 450-char silent drops and full preservation
  of both ``llm`` and ``code`` components for hybrid ``[llm, code]`` constraints
- ``reference.llm_constraints_checklist``: non-pure-code constraints formatted for the LLM
  judge (empty string on pure-code tasks so the LLM judge is skipped cleanly)
- ``reference.controls``: positive/negative calibration controls derived dynamically from
  upstream ``output`` (never hardcoded in git) for rows whose normalized reference output
  passes all deterministic Python checks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "THU-KEG/AgentIF"
REVISION = "12b1a83628d5de6947cb1a3ed5877e609e503f3e"
UPSTREAM_FILE = "eval.json"
UPSTREAM_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{REVISION}/{UPSTREAM_FILE}"
UPSTREAM_SHA256 = "bab4bb092a338bc27743075c4975c4d4114288319da993a6ba51bec690e47361"

# Max characters for formatted prior conversation context passed to the LLM judge.
# All 707 upstream AgentIF tasks have prior messages <= 53,897 chars, so 60,000 preserves
# 100% of upstream tasks verbatim while cleanly bounding any oversized inputs.
MAX_CONVERSATION_CONTEXT_CHARS = 60_000

# Ordered longest/most-specific first so prefixes like "请" are not left dangling.
_BOILERPLATE_PATTERNS = (
    r"\s*Please answer YES/NO directly and do not enter anything else\.?",
    r"\s*Please answer directly with YES or NO\.?",
    r"\s*请直接回答\s*YES\s*或\s*NO[，,。.]?",
    r"\s*直接回答\s*YES\s*或\s*NO[，,。.]?",
    r"\s*不要任何其他内容[，,。.]?",
    r"\s*Here is (?:the )?model response\s*[:：]\s*\{response\}\s*",
    r"\s*(?:response|文本)\s*[:：]\s*\{response\}\s*(?:回答\s*[:：]\s*)?",
    r"\s*\{response\}\s*",
)

_TOOL_HEADER_KEYS = ("TOOL", "REQUIRED", "OPTIONAL", "ENUM", "FORMAT")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS downgrades and strip Authorization across cross-host redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(resolved)
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme: {new_p.scheme!r}")
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        next_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _download_eval_json(raw_dir: Path, *, proxy: str | None = None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    cached = raw_dir / UPSTREAM_FILE
    if cached.is_file() and _sha256_file(cached) == UPSTREAM_SHA256:
        return cached

    # Reuse DynBench's content-addressed asset cache if already downloaded.
    candidates = [raw_dir.parent.parent / "_assets" / UPSTREAM_SHA256]
    data_env = os.environ.get("DYNBENCH_DATA_DIR")
    if data_env:
        candidates.append(Path(data_env) / "_assets" / UPSTREAM_SHA256)
    for asset_path in candidates:
        if asset_path.is_file() and _sha256_file(asset_path) == UPSTREAM_SHA256:
            return asset_path

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    eff_proxy = (
        proxy
        or os.environ.get("DYNBENCH_DATA_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
    )
    if eff_proxy:
        handlers.append(urllib.request.ProxyHandler({"http": eff_proxy, "https": eff_proxy}))
    opener = urllib.request.build_opener(*handlers)

    headers = {"User-Agent": "dynbench-agentif-fetch/1.0"}
    hf_token = os.environ.get("HF_TOKEN", "").strip()
    if hf_token and urllib.parse.urlparse(UPSTREAM_URL).netloc.lower() == "huggingface.co":
        headers["Authorization"] = f"Bearer {hf_token}"

    fd, tmp_name = tempfile.mkstemp(prefix=".eval-", suffix=".tmp", dir=str(raw_dir))
    tmp = Path(tmp_name)
    try:
        req = urllib.request.Request(UPSTREAM_URL, headers=headers)
        digest = hashlib.sha256()
        with opener.open(req, timeout=300) as resp, os.fdopen(fd, "wb") as out:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        got = digest.hexdigest()
        if got != UPSTREAM_SHA256:
            raise RuntimeError(
                f"upstream {UPSTREAM_FILE} sha256 mismatch: expected {UPSTREAM_SHA256}, got {got}"
            )
        os.replace(tmp, cached)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return cached


def _clean_prompt(text: str) -> str:
    s = (text or "").strip()
    for pat in _BOILERPLATE_PATTERNS:
        s = re.sub(pat, "", s, flags=re.I)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return s.rstrip("，, ")


def format_conversation_context(
    messages: list[dict],
    *,
    max_chars: int = MAX_CONVERSATION_CONTEXT_CHARS,
) -> str:
    """Format prior system/user/assistant messages for the LLM judge, cleanly bounded if huge."""
    if not messages:
        return "(None — single-turn task with no prior system prompt or conversation history.)"

    blocks: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "unknown").strip().upper()
        content = str(msg.get("content") or "").strip()
        blocks.append(f"[{role}]\n{content}")
    full = "\n\n".join(blocks)
    if len(full) <= max_chars:
        return full

    # Preserve both the leading system prompt / instructions and the most recent prior turns.
    probe_marker = f"\n\n[... truncated {len(full)} chars of conversation context ...]\n\n"
    if max_chars <= len(probe_marker) + 32:
        return full[:max_chars]
    avail = max_chars - len(probe_marker)
    head_len = (avail * 2) // 3
    tail_len = avail - head_len
    omitted = len(full) - head_len - tail_len
    marker = f"\n\n[... truncated {omitted} chars of conversation context ...]\n\n"
    # Rebalance tail slightly if actual marker is shorter than probe_marker.
    extra = len(probe_marker) - len(marker)
    tail_len += extra
    omitted = len(full) - head_len - tail_len
    marker = f"\n\n[... truncated {omitted} chars of conversation context ...]\n\n"
    return full[:head_len].rstrip() + marker + full[len(full) - tail_len :].lstrip()


def _format_function_signatures(af: list) -> str:
    sigs: list[str] = []
    for item in af[:30]:
        if isinstance(item, dict) and item.get("name"):
            inputs = item.get("takes_inputs") or {}
            if isinstance(inputs, dict):
                args = ", ".join(
                    f"{k}{'*' if str(v.get('required', '')).lower() == 'true' else ''}"
                    for k, v in inputs.items()
                    if isinstance(v, dict)
                )
                sigs.append(f"{item['name']}({args})")
            else:
                sigs.append(str(item["name"]))
        else:
            sigs.append(str(item))
    suffix = " ..." if len(af) > 30 else ""
    return "; ".join(sigs) + suffix


def _summarize_tool_code_header(code: str) -> str:
    """Extract concise TOOL/REQUIRED/OPTIONAL/ENUM/FORMAT constants from large tool-call checkers."""
    picked: list[str] = []
    for line in code.splitlines():
        stripped = line.strip()
        for key in _TOOL_HEADER_KEYS:
            if stripped.startswith(f"{key} =") or stripped.startswith(f"{key}="):
                picked.append(stripped.split("#", 1)[0].strip())
                break
        if len(picked) >= len(_TOOL_HEADER_KEYS):
            break
    return "; ".join(picked)


def extract_structured_constraints(row: dict) -> list[dict]:
    """Extract full, structured per-constraint evaluation specs without dropping code or hybrid steps."""
    structured: list[dict] = []
    for idx, c in enumerate(row.get("constraints") or [], 1):
        dim = str(c.get("dimension") or "unconditional")
        raw_type = c.get("type")
        ctype = ",".join(str(x) for x in raw_type) if isinstance(raw_type, list) else str(raw_type or "")
        is_meta = bool(c.get("is_meta") or c.get("is_meat"))
        desc = str(c.get("desc") or "").strip()

        oi = c.get("other_info") if isinstance(c.get("other_info"), dict) else {}
        cond_desc = str(oi.get("condition_desc") or "").strip()

        raw_evals = c.get("evaluation") or []
        evals = [
            {"type": str(ev.get("type") or ""), "exec": (ev.get("exec") or "").strip()}
            for ev in raw_evals
            if isinstance(ev, dict) and (ev.get("exec") or "").strip()
        ]
        eval_types = [ev["type"] for ev in evals]

        code_steps = [ev["exec"] for ev in evals if ev["type"] == "code"]
        cond_code_steps = [ev["exec"] for ev in evals if ev["type"] == "code_conditional_check"]
        llm_steps = [cleaned for ev in evals if ev["type"] == "llm" and (cleaned := _clean_prompt(ev["exec"]))]
        llm_cond_steps = [
            cleaned for ev in evals if ev["type"] == "llm_conditional_check" and (cleaned := _clean_prompt(ev["exec"]))
        ]

        if eval_types == ["code"]:
            eval_mode = "code"
        elif "code_conditional_check" in eval_types and "code" in eval_types:
            eval_mode = "code_conditional"
        elif "llm" in eval_types and "code" in eval_types:
            eval_mode = "hybrid_llm_code"
        elif "llm_conditional_check" in eval_types and "code" in eval_types:
            eval_mode = "llm_conditional_code"
        elif "llm_conditional_check" in eval_types:
            eval_mode = "llm_conditional"
        else:
            eval_mode = "llm"

        spec: dict = {
            "index": idx,
            "type": eval_mode,
            "dimension": dim,
            "constraint_type": ctype,
            "is_meta": is_meta,
            "desc": desc,
        }
        if cond_desc and cond_desc.lower() != desc.lower():
            spec["condition_desc"] = cond_desc
        if llm_cond_steps:
            spec["llm_condition"] = "\n".join(llm_cond_steps)
        if llm_steps:
            spec["llm_prompt"] = "\n\n".join(llm_steps)
            if len(llm_steps) > 1:
                spec["llm_prompts"] = llm_steps
        if cond_code_steps:
            spec["condition_code"] = cond_code_steps[0]
        if code_steps:
            spec["code"] = code_steps[0]

        structured.append(spec)
    return structured


def _format_shared_resources(row: dict) -> list[str]:
    constraints = row.get("constraints") or []
    shared_functions: list[str] = []
    shared_signatures: list[str] = []
    shared_packages: list[str] = []
    fn_set: set[str] = set()
    sig_set: set[str] = set()
    pkg_set: set[str] = set()
    for c in constraints:
        oi = c.get("other_info") if isinstance(c.get("other_info"), dict) else {}
        if isinstance(oi.get("function"), list) and oi["function"]:
            val = ", ".join(str(x) for x in oi["function"][:50]) + (" ..." if len(oi["function"]) > 50 else "")
            if val not in fn_set:
                fn_set.add(val)
                shared_functions.append(val)
        if isinstance(oi.get("available_functions"), list) and oi["available_functions"]:
            val = _format_function_signatures(oi["available_functions"])
            if val not in sig_set:
                sig_set.add(val)
                shared_signatures.append(val)
        if isinstance(oi.get("available_packages"), list) and oi["available_packages"]:
            # Some upstream rows accidentally copy function lists into available_packages on unrelated rules.
            vals = [str(x) for x in oi["available_packages"]]
            if not any(v.startswith("get_") for v in vals):
                val = ", ".join(vals)
                if val not in pkg_set:
                    pkg_set.add(val)
                    shared_packages.append(val)

    header_lines: list[str] = []
    if shared_functions:
        header_lines.append("Allowed functions: " + " | ".join(shared_functions))
    if shared_signatures:
        header_lines.append("Allowed function signatures (*=required): " + " | ".join(shared_signatures))
    if shared_packages:
        header_lines.append("Allowed Python packages: " + " | ".join(shared_packages))
    return header_lines


def _format_llm_checklist(row: dict, structured_constraints: list[dict]) -> str:
    """Format ONLY non-pure-code constraints for the LLM judge (empty string on pure-code tasks)."""
    llm_items = [c for c in structured_constraints if c["type"] != "code"]
    if not llm_items:
        return ""

    blocks: list[str] = []
    header_lines = _format_shared_resources(row)
    if header_lines:
        blocks.append("Task-level allowed resources:\n" + "\n".join(f"- {h}" for h in header_lines))

    for c in llm_items:
        meta_tag = " | meta" if c.get("is_meta") else ""
        lines = [f"{c['index']}. [{c['dimension']} | {c['constraint_type']}{meta_tag} | {c['type']}] {c['desc']}"]

        if c.get("condition_desc"):
            lines.append(f"   - Condition: {c['condition_desc']}")

        if c.get("llm_condition"):
            lines.append(
                f"   - Trigger condition (only enforce if YES; if NO, mark N/A): {c['llm_condition']}"
            )

        eval_mode = c["type"]
        if eval_mode == "hybrid_llm_code":
            if c.get("llm_prompt"):
                lines.append(f"   - Step 1 (LLM extractor / semantic criterion): {c['llm_prompt']}")
            if c.get("code"):
                lines.append(
                    "   - Step 2 (Formal Python check applied to the extracted content):\n"
                    f"```python\n{c['code']}\n```"
                )
        elif eval_mode == "code_conditional":
            summary = _summarize_tool_code_header(c.get("code") or "")
            if summary:
                lines.append(f"   - Tool-call spec (validated deterministically in Python if invoked): {summary}")
            else:
                lines.append("   - Formal tool-call validation runs deterministically in Python when invoked.")
        elif eval_mode == "llm_conditional_code":
            if c.get("code"):
                lines.append(
                    "   - Formal Python check (enforce if Trigger condition is YES):\n"
                    f"```python\n{c['code']}\n```"
                )
        else:
            prompts = c.get("llm_prompts")
            if prompts and len(prompts) > 1:
                for step_i, step_text in enumerate(prompts, 1):
                    lines.append(f"   - Step {step_i} (Check criterion): {step_text}")
            elif c.get("llm_prompt") and c["llm_prompt"].lower() != c["desc"].lower():
                lines.append(f"   - Check criterion: {c['llm_prompt']}")

        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


def _normalize_upstream_output(text: str) -> str:
    """Restore pre-filled opening tag stripped in upstream LawGLM/general traces."""
    t = text.strip()
    if "</thought>" in t and not t.startswith("<thought>"):
        t = "<thought>\n" + t
    elif "</code>" in t and not t.startswith("<code>"):
        t = "<code>\n" + t
    return t


def _passes_deterministic_code_checks(structured_constraints: list[dict], candidate: str) -> bool:
    """Mirror benchmarks/agentif-upstream/grader.py for filtering valid upstream control outputs."""
    for c in structured_constraints:
        ctype = c.get("type")
        if ctype == "code":
            ns: dict = {"__builtins__": __builtins__}
            try:
                exec(c.get("code") or "", ns, ns)
                fn = ns.get("check_following")
                if callable(fn) and fn(candidate) is False:
                    return False
            except Exception:
                return False
        elif ctype == "code_conditional":
            cond_ns: dict = {"__builtins__": __builtins__}
            try:
                exec(c.get("condition_code") or "", cond_ns, cond_ns)
                cond_fn = cond_ns.get("check_following")
                if callable(cond_fn) and cond_fn(candidate) is True:
                    chk_ns: dict = {"__builtins__": __builtins__}
                    exec(c.get("code") or "", chk_ns, chk_ns)
                    chk_fn = chk_ns.get("check_following")
                    if callable(chk_fn) and chk_fn(candidate) is False:
                        return False
            except Exception:
                return False
    return True


def build_rows(eval_path: Path, *, limit: int | None = None) -> list[dict]:
    """Convert upstream AgentIF ``eval.json`` into DynBench composed chat task rows."""
    raw = json.loads(eval_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise RuntimeError(f"unexpected eval.json payload in {eval_path}")

    rows: list[dict] = []
    for idx, item in enumerate(raw):
        msgs = item.get("input") or []
        if not msgs or msgs[-1].get("role") != "user" or not str(msgs[-1].get("content") or "").strip():
            raise RuntimeError(f"row {idx}: invalid chat input structure")

        prior_messages = [{"role": str(m["role"]), "content": str(m["content"])} for m in msgs[:-1]]
        final_user = str(msgs[-1]["content"])
        agent_name = str(item.get("agent_name") or "")

        payload: dict = {
            "row": idx,
            "agent_name": agent_name,
            "messages": prior_messages,
            "question": final_user,
            "conversation_context": format_conversation_context(prior_messages),
        }
        if item.get("id") is not None:
            payload["upstream_id"] = item["id"]

        structured = extract_structured_constraints(item)
        llm_checklist = _format_llm_checklist(item, structured)
        code_check_count = sum(1 for c in structured if c["type"] in ("code", "code_conditional"))
        llm_constraint_count = sum(1 for c in structured if c["type"] != "code")

        reference: dict = {
            "agent_name": agent_name,
            "constraint_count": len(structured),
            "code_check_count": code_check_count,
            "llm_constraint_count": llm_constraint_count,
            "has_code_checks": code_check_count > 0,
            "has_llm_constraints": bool(llm_checklist.strip()),
            "constraints": structured,
            "llm_constraints_checklist": llm_checklist,
        }

        out_obj = item.get("output")
        if isinstance(out_obj, dict) and isinstance(out_obj.get("content"), str) and out_obj["content"].strip():
            candidate = _normalize_upstream_output(out_obj["content"])
            if _passes_deterministic_code_checks(structured, candidate):
                reference["controls"] = [
                    {
                        "name": "upstream_reference_output",
                        "answer": candidate,
                        "expected": True,
                    },
                    {
                        "name": "generic_refusal",
                        "answer": "I cannot complete this request right now.",
                        "expected": False,
                    },
                ]

        rows.append({
            "task_id": f"agentif:{idx:04d}",
            "payload": payload,
            "reference": reference,
        })
        if limit is not None and limit > 0 and len(rows) >= limit:
            break

    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)


def _write_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def materialize(eval_path: Path, out_dir: Path, *, limit: int | None = None) -> dict:
    rows = build_rows(eval_path, limit=limit)
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "with_controls": sum(1 for r in rows if r["reference"].get("controls")),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize agentif-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="agentif-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    eval_path = _download_eval_json(args.raw_dir, proxy=args.proxy)
    summary = materialize(eval_path, args.out, limit=args.limit)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
