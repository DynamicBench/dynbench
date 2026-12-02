"""On-demand upstream fetcher for agentif-upstream (THU-KEG/AgentIF, 707 tasks, CC-BY-NC-4.0).

Invoked by ``dynbench data pull --select agentif-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/agentif-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id agentif-upstream [--limit N]

Fetches ``eval.json`` directly from pinned Hugging Face revision
``THU-KEG/AgentIF@12b1a83628d5de6947cb1a3ed5877e609e503f3e``, verifies its SHA-256, and
materializes all 707 agentic instruction-following tasks into gitignored
``data/benchmarks/agentif-upstream/tasks.jsonl`` (zero raw CC-BY-NC-4.0 text committed to git):

- ``payload.messages``: all prior system/user/assistant turns (``input[:-1]``)
- ``payload.question``: the final user turn (``input[-1]["content"]``)
- ``reference.constraints_checklist``: complete official per-task constraint checklist
  (including ``desc``, ``dimension``, ``type``, ``is_meta``, ``other_info`` resources/conditions,
  and official ``evaluation`` trigger conditions & verification criteria)
- ``reference.controls``: positive/negative calibration controls derived dynamically from
  upstream ``output`` (never hardcoded in git) for rows whose normalized reference output
  passes all pure-code checks.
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


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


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

    handlers: list[urllib.request.BaseHandler] = []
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


def _format_checklist(row: dict) -> str:
    constraints = row.get("constraints") or []

    # Hoist repeated task-wide allowed resource lists once at the top to keep the checklist compact.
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

    blocks: list[str] = []
    if header_lines:
        blocks.append("Task-level allowed resources:\n" + "\n".join(f"- {h}" for h in header_lines))

    for idx, c in enumerate(constraints, 1):
        dim = str(c.get("dimension") or "unconditional")
        raw_type = c.get("type")
        ctype = ",".join(str(x) for x in raw_type) if isinstance(raw_type, list) else str(raw_type or "")
        is_meta = bool(c.get("is_meta") or c.get("is_meat"))
        meta_tag = " | meta" if is_meta else ""
        desc = str(c.get("desc") or "").strip()
        lines = [f"{idx}. [{dim} | {ctype}{meta_tag}] {desc}"]

        oi = c.get("other_info") if isinstance(c.get("other_info"), dict) else {}
        if oi.get("condition_desc"):
            cond_desc = str(oi["condition_desc"]).strip()
            if cond_desc and cond_desc.lower() != desc.lower():
                lines.append(f"   - Condition: {cond_desc[:350]}")

        evals = c.get("evaluation") or []
        eval_types = [e.get("type") for e in evals]
        for ev in evals:
            etype = ev.get("type")
            raw_exec = (ev.get("exec") or "").strip()
            if not raw_exec:
                continue
            if etype == "llm_conditional_check":
                cleaned = _clean_prompt(raw_exec)
                if cleaned:
                    lines.append(f"   - Trigger condition (only enforce if YES; if NO, mark N/A): {cleaned[:350]}")
            elif etype == "llm":
                # When paired with a downstream code checker, the llm step is a structured extractor.
                if "code" in eval_types:
                    continue
                cleaned = _clean_prompt(raw_exec)
                if cleaned and cleaned.lower() != desc.lower():
                    lines.append(f"   - Check criterion: {cleaned[:400]}")
            elif etype == "code":
                # Skip code steps that operate on an upstream LLM extractor's intermediate list output
                # rather than the raw model response.
                if "llm" in eval_types:
                    continue
                if len(raw_exec) <= 450:
                    one_line = " ".join(ln.strip() for ln in raw_exec.splitlines() if ln.strip())
                    lines.append(f"   - Formal check: `{one_line}`")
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


def _passes_pure_code_checks(row: dict, candidate: str) -> bool:
    for c in row.get("constraints") or []:
        evals = c.get("evaluation") or []
        if len(evals) == 1 and evals[0].get("type") == "code":
            code = evals[0].get("exec") or ""
            ns: dict = {}
            try:
                exec(code, ns, ns)
                fn = ns.get("check_following")
                if callable(fn):
                    res = fn(candidate)
                    if res is False:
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
        }
        if item.get("id") is not None:
            payload["upstream_id"] = item["id"]

        constraints = item.get("constraints") or []
        reference: dict = {
            "agent_name": agent_name,
            "constraint_count": len(constraints),
            "constraints_checklist": _format_checklist(item),
        }

        out_obj = item.get("output")
        if isinstance(out_obj, dict) and isinstance(out_obj.get("content"), str) and out_obj["content"].strip():
            candidate = _normalize_upstream_output(out_obj["content"])
            if _passes_pure_code_checks(item, candidate):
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
