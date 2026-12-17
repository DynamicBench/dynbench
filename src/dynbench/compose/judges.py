"""Model-judged graders for composed tasks: ``judge`` (one verdict), ``rubric-judge`` (one verdict per rubric item)
and ``pairwise-judge`` (the answer against a reference deliverable).

The judge sees only what the template names. Template fields come from the composition:
``{"fields": {"question": "payload.question", "target": "reference.answer", "context": "reference.judge_context"}}``
plus ``predicted_answer`` (the extracted answer). So a benchmark whose model input is a long document set can give
the judge only the short question (AA-LCR), and the reference never reaches the model under test.

Verdict formats (``verdict``):
- ``{"format": "letter"}``: one of A / B / C (strict, see judge.parse_verdict); passes on ``pass`` (default "A");
- ``{"format": "json", "field": "verdict", "pass": ["CORRECT"], "fail": ["INCORRECT"]}``;
- ``{"format": "field", "field": "Equivalence Judgement", "pass": ["TRUE"], "fail": ["FALSE"]}``: the value under a
  heading or after ``<field>:`` (Omni-Judge);
- ``{"format": "word", "pass": ["YES"], "fail": ["NO"]}``: the whole reply is one word.
A reply that is none of these is ``judge_unparsed``: unscored, retried on ``--resume``.
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor

from ..benchmarks.base import TRUNCATED, sha
from ..core.models import TaskInput, TaskSpec


DEFAULT_RUBRIC_CHUNK_SIZE = 25


def _resolve_judge_workers(ctx, count: int, *, default_workers: int = 1) -> int:
    """Resolve bounded intra-task judge concurrency from ``ctx.options`` (default ``default_workers``)."""
    if count <= 1:
        return 1
    opts = getattr(ctx, "options", None)
    raw = None
    if isinstance(opts, dict):
        raw = opts.get("rubric_jobs")
        if raw is None:
            raw = opts.get("grade_jobs")
    if raw is None:
        return max(1, min(8, count, int(default_workers)))
    try:
        workers = int(raw)
    except (TypeError, ValueError):
        return max(1, min(8, count, int(default_workers)))
    return max(1, min(8, count, workers))


def _resolve_rubric_chunk_size(options: dict, ctx) -> int:
    """Resolve batch rubric chunk size (default 25; <= 0 disables chunking)."""
    raw = options.get("rubric_chunk_size")
    if raw is None:
        ctx_opts = getattr(ctx, "options", None)
        if isinstance(ctx_opts, dict):
            raw = ctx_opts.get("rubric_chunk_size")
    if raw is None:
        return DEFAULT_RUBRIC_CHUNK_SIZE
    try:
        size = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_RUBRIC_CHUNK_SIZE
    return size if size > 0 else 0


def _parse_bool_array(text: str | None, expected_len: int) -> list[bool] | None:
    """Extract the last valid JSON boolean array of ``expected_len`` from judge text."""
    for candidate in reversed(re.findall(r"\[[^\[\]]*\]", text or "")):
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, list) and len(parsed) == expected_len and all(isinstance(v, bool) for v in parsed):
            return parsed
    return None


def _lookup(path: str, payload: dict, reference: dict, answer: str):
    if path == "answer":
        return answer
    scope, _, key = path.partition(".")
    source = {"payload": payload, "reference": reference}.get(scope)
    if source is None:
        raise ValueError(f"judge field {path!r}: use payload.<field>, reference.<field> or answer")
    value = source
    for part in key.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return "" if value is None else value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _upper(values) -> set:
    return {str(x).strip().upper() for x in values}


def repair_json_backslashes(text: str) -> str:
    """Double lone invalid JSON backslashes (e.g. LaTeX ``\\langle``) without corrupting valid ``\\\\`` pairs."""
    return re.sub(
        r'\\(["\\/bfnrt]|u[0-9a-fA-F]{4})|\\',
        lambda m: m.group(0) if m.group(1) else r"\\",
        text,
    )


def _value(text: str, verdict: dict) -> str | None:
    """The verdict word of a json / field / word format reply, upper-cased; None when absent."""
    fmt = verdict.get("format", "letter")
    if fmt == "json":
        value = None
        field = verdict.get("field", "verdict")
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I).strip()
        # Retry with invalid JSON backslashes (e.g., LaTeX `\(`, `\[`, `\alpha` inside `"reason"`) escaped.
        variants = [cleaned]
        repaired = repair_json_backslashes(cleaned)
        if repaired != cleaned:
            variants.append(repaired)
        candidates = []
        for candidate_text in variants:
            try:
                obj = json.loads(candidate_text)
                if isinstance(obj, dict) and field in obj:
                    candidates.append(obj)
            except ValueError:
                pass
            if not candidates:
                decoder = json.JSONDecoder()
                for idx, ch in enumerate(candidate_text):
                    if ch != "{":
                        continue
                    try:
                        obj, _ = decoder.raw_decode(candidate_text, idx)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and field in obj:
                        candidates.append(obj)
            if candidates:
                break
        if candidates:
            value = candidates[-1][field]
    elif fmt == "field":
        name = re.escape(verdict["field"])
        match = (re.search(rf"^#+\s*{name}\s*:?\s*\n+\s*([^\n]+)", text, re.I | re.M)
                 or re.search(rf"{name}\s*[:：]\s*([^\n]+)", text, re.I))
        value = match.group(1) if match else None
    elif fmt == "word":
        value = text
    else:
        raise ValueError(f"unknown verdict format {fmt!r}")
    return None if value is None else re.sub(r"[*`\"'.]", "", str(value)).strip().upper()


def parse(text: str, verdict: dict) -> bool | None:
    """True (pass), False (fail) or None (not a verdict this format accepts)."""
    if verdict.get("format", "letter") == "letter":
        from ..benchmarks.kinds.judge import parse_verdict
        letter = parse_verdict(text)
        return None if letter is None else letter in _upper(verdict.get("pass", ["A"]))
    word = _value(text, verdict)
    if word in _upper(verdict.get("pass", ["CORRECT", "TRUE", "YES"])):
        return True
    if word in _upper(verdict.get("fail", ["INCORRECT", "FALSE", "NO"])):
        return False
    return None


def parse_preference(text: str, verdict: dict) -> str | None:
    """"A", "B" or "TIE" for a pairwise reply (formats json / field / word); None when it is none of them."""
    word = _value(text, {"format": "word", **verdict})
    for choice in ("A", "B", "TIE"):
        if word in _upper(verdict.get(choice.lower(), [choice])):
            return choice
    return None


def _keep_answers(ctx) -> bool:
    opts = getattr(ctx, "options", None)
    return bool(isinstance(opts, dict) and opts.get("keep_answers"))


def _judge_max_tokens(ctx, options: dict, default_tokens: int) -> int:
    explicit = options.get("max_tokens")
    if explicit is not None:
        return int(explicit)
    return max(default_tokens, int(getattr(ctx, "max_output_tokens", default_tokens) or default_tokens))


def call(ctx, prompt: str, task_id: str, max_tokens: int | None = None, *, images: list[bytes] | None = None) -> dict:
    """One judge request (text or multimodal MLLM when ``images`` are provided); never raises on model errors."""
    from ..adapters.models.api import ModelError
    from .assets import content as build_content
    if ctx.judge is None:
        return {"judge_status": "judge_not_configured", "passed": None}
    effective_tokens = (
        int(max_tokens)
        if max_tokens is not None
        else max(2048, int(getattr(ctx, "max_output_tokens", 2048) or 2048))
    )
    spec = TaskSpec(prompt_template="{question}", max_output_tokens=effective_tokens, grader="judge-call")
    started = time.time()
    img_hashes = [sha(b) for b in (images or [])]
    info = {**{"judge_" + k: v for k, v in ctx.judge.describe().items()},
            "judge_prompt_sha256": sha(prompt + ("\n" + "\n".join(img_hashes) if img_hashes else ""))}
    if img_hashes:
        info["judge_multimodal"] = True
        info["judge_image_count"] = len(img_hashes)
    try:
        if images:
            response = ctx.judge.adapter.chat([{"role": "user", "content": build_content(prompt, images)}], spec)
        else:
            response = ctx.judge.adapter.generate(TaskInput(task_id, prompt, (), "judge"), spec, 0)
    except ModelError as error:
        return {**info, "judge_status": error.status, "passed": None, "judge_latency_s": round(time.time() - started, 2)}
    cached = bool(getattr(response, "cache_hit", False))
    truncated = response.finish_reason in TRUNCATED
    return {**info, "judge_status": "judge_truncated" if truncated else "judge_response", "judge_text": response.text,
            "judge_truncated": truncated,
            "judge_cache_hit": cached,
            "judge_usage": {} if cached else response.usage,
            "judge_returned_model": response.returned_model, "judge_response_sha256": sha(response.text),
            "judge_latency_s": round(time.time() - started, 2)}


def judge(answer: str, reference: dict, payload: dict, options: dict, ctx, task_id: str, template: str,
          *, images: list[bytes] | None = None) -> dict:
    skip_path = options.get("skip_if_empty")
    if skip_path:
        raw_skip = _lookup(skip_path, payload, reference, answer)
        if not str(raw_skip).strip() or raw_skip in ("[]", "{}"):
            return {"judge_status": "skipped_empty", "skipped": True, "passed": True}
    fields = {name: _lookup(path, payload, reference, answer)
              for name, path in options.get("fields", {"question": "payload.question", "target": "reference.answer"}).items()}
    prompt = template.format(**fields, predicted_answer=answer)
    judge_imgs = images if options.get("include_images") else None
    out = call(ctx, prompt, task_id, _judge_max_tokens(ctx, options, 2048), images=judge_imgs)
    text = out.pop("judge_text", None)
    keep = {"judge_response": text} if (_keep_answers(ctx) and text is not None) else {}
    if out.get("judge_truncated"):
        return {**out, "judge_status": "judge_truncated", "passed": None, **keep}
    if out.get("judge_status") != "judge_response":
        return {**out, **keep}
    verdict = parse(text, options.get("verdict", {"format": "letter"}))
    return {**out, "judge_status": "judge_response" if verdict is not None else "judge_unparsed", "passed": verdict, **keep}


def _merge_judge_info(acc: dict, out: dict) -> dict:
    """Accumulate judge_usage token counts and judge_latency_s across multi-call rubric/pairwise grading."""
    if not acc:
        return dict(out)
    merged = {**acc, **out}
    if isinstance(acc.get("judge_latency_s"), (int, float)) and isinstance(out.get("judge_latency_s"), (int, float)):
        merged["judge_latency_s"] = round(float(acc["judge_latency_s"]) + float(out["judge_latency_s"]), 2)
    u1, u2 = acc.get("judge_usage"), out.get("judge_usage")
    if isinstance(u1, dict) or isinstance(u2, dict):
        usage = dict(u1 or {})
        for k, v in (u2 or {}).items():
            if isinstance(v, int) and not isinstance(v, bool) and isinstance(usage.get(k, 0), int) and not isinstance(usage.get(k, 0), bool):
                usage[k] = usage.get(k, 0) + v
            else:
                usage[k] = v
        merged["judge_usage"] = usage
    return merged


def _merge_remaining_cost(info: dict, remaining: list[dict], extra_meta: dict) -> dict:
    """Merge ``judge_usage`` and ``judge_latency_s`` from completed parallel calls without clobbering status."""
    merged = dict(info)
    for out in remaining:
        cost_only = {k: out[k] for k in ("judge_usage", "judge_latency_s") if k in out}
        if cost_only:
            merged = _merge_judge_info(merged, cost_only)
    if extra_meta:
        merged.update(extra_meta)
    return merged


def _call_prompts(ctx, prompts: list[str], task_id: str, max_tok: int,
                  *, images: list[bytes] | None = None, default_workers: int = 1):
    """Run multiple judge prompts in parallel (when workers > 1) or lazily sequentially."""
    workers = _resolve_judge_workers(ctx, len(prompts), default_workers=default_workers)
    extra_meta: dict = {}
    if workers > 1:
        wall_started = time.time()
        with ThreadPoolExecutor(max_workers=workers) as ex:
            outputs = list(
                ex.map(
                    lambda item: call(ctx, item[1], f"{task_id}#{item[0]}", max_tok, images=images),
                    enumerate(prompts),
                )
            )
        extra_meta["judge_wall_latency_s"] = round(time.time() - wall_started, 2)
        extra_meta["judge_parallel_workers"] = workers
        return outputs, extra_meta
    return (call(ctx, p, f"{task_id}#{i}", max_tok, images=images) for i, p in enumerate(prompts)), extra_meta


def rubric_judge(answer: str, reference: dict, payload: dict, options: dict, ctx, task_id: str, template: str,
                 *, images: list[bytes] | None = None) -> dict:
    """``reference.rubrics``: [{"text", "weight"?}] or strings. ``mode``: per-item (one request each, verdict per
    item) or batch (JSON list of booleans; automatically chunked into slices of <= ``rubric_chunk_size`` [default 25]
    and evaluated concurrently when ``len(rubrics) > rubric_chunk_size``). Passed when the weighted share of satisfied
    items reaches ``threshold`` (default 1.0: all). Negative weights are penalties (an item the answer must not
    satisfy)."""
    text_key = str(options.get("text_key") or "text")
    weight_key = str(options.get("weight_key") or "weight")
    rubrics = [r if isinstance(r, dict) else {text_key: r} for r in reference.get("rubrics", [])]
    if not rubrics:
        raise ValueError(f"{task_id}: rubric-judge needs reference.rubrics")
    if not answer.strip():
        return {
            "passed": False,
            "score": 0.0,
            "rubric_score": 0.0,
            "rubric_items": len(rubrics),
            "rubric_satisfied": 0,
            "metric_kind": "rubric",
            "judge_status": "empty_answer",
        }
    base = {name: _lookup(path, payload, reference, answer)
            for name, path in options.get("fields", {"question": "payload.question"}).items()}
    judge_imgs = images if options.get("include_images") else None
    keep_judge = _keep_answers(ctx)
    verdicts, judge_texts, info = [], [], {}

    def _rubric_text(item: dict) -> str:
        val = item.get(text_key)
        if val is None:
            val = item.get("text")
        return "" if val is None else str(val)

    def _rubric_weight(item: dict) -> float:
        val = item.get(weight_key)
        if val is None:
            val = item.get("weight")
        return 1.0 if val is None else float(val)

    if options.get("mode", "per-item") == "batch":
        max_tok = _judge_max_tokens(ctx, options, 4096)
        chunk_size = _resolve_rubric_chunk_size(options, ctx)
        if chunk_size > 0 and len(rubrics) > chunk_size:
            chunks = [rubrics[start:start + chunk_size] for start in range(0, len(rubrics), chunk_size)]
            prompts = []
            for chunk in chunks:
                listing = "\n".join(f"{i + 1}. {_rubric_text(r)}" for i, r in enumerate(chunk))
                chunk_base = dict(base)
                if "rubric_count" in chunk_base:
                    chunk_base["rubric_count"] = str(len(chunk))
                prompts.append(template.format(**chunk_base, rubric=listing, predicted_answer=answer))
            outputs, extra_meta = _call_prompts(
                ctx, prompts, task_id, max_tok, images=judge_imgs, default_workers=min(4, len(chunks)),
            )
            is_parallel = isinstance(outputs, list)
            for chunk_idx, (chunk, out) in enumerate(zip(chunks, outputs)):
                text = out.pop("judge_text", None)
                if keep_judge and text is not None:
                    judge_texts.append(text)
                info = _merge_judge_info(info, out)
                if out.get("judge_truncated") or out.get("judge_status") != "judge_response":
                    if is_parallel:
                        info = _merge_remaining_cost(info, outputs[chunk_idx + 1:], extra_meta)
                    status = "judge_truncated" if out.get("judge_truncated") else info.get("judge_status")
                    keep = {"judge_response": "\n---\n".join(judge_texts)} if (keep_judge and judge_texts) else {}
                    return {
                        **info,
                        "judge_status": status,
                        "passed": None,
                        "rubric_items_judged": len(verdicts),
                        "rubric_chunks": len(chunks),
                        "rubric_chunk_size": chunk_size,
                        "rubric_chunks_judged": chunk_idx,
                        **keep,
                    }
                chunk_values = _parse_bool_array(text, len(chunk))
                if chunk_values is None:
                    if is_parallel:
                        info = _merge_remaining_cost(info, outputs[chunk_idx + 1:], extra_meta)
                    keep = {"judge_response": "\n---\n".join(judge_texts)} if (keep_judge and judge_texts) else {}
                    return {
                        **info,
                        "judge_status": "judge_unparsed",
                        "passed": None,
                        "rubric_items_judged": len(verdicts),
                        "rubric_chunks": len(chunks),
                        "rubric_chunk_size": chunk_size,
                        "rubric_chunks_judged": chunk_idx,
                        **keep,
                    }
                verdicts.extend(chunk_values)
            if extra_meta:
                info.update(extra_meta)
            if keep_judge and judge_texts:
                info["judge_response"] = "\n---\n".join(judge_texts)
            info["rubric_chunks"] = len(chunks)
            info["rubric_chunk_size"] = chunk_size
        else:
            listing = "\n".join(f"{i + 1}. {_rubric_text(r)}" for i, r in enumerate(rubrics))
            out = call(ctx, template.format(**base, rubric=listing, predicted_answer=answer), task_id,
                       max_tok, images=judge_imgs)
            text = out.pop("judge_text", None)
            info = out
            keep = {"judge_response": text} if (keep_judge and text is not None) else {}
            if out.get("judge_truncated"):
                return {**out, "judge_status": "judge_truncated", "passed": None, **keep}
            if out.get("judge_status") != "judge_response":
                return {**out, "passed": None, **keep}
            values = _parse_bool_array(text, len(rubrics))
            if values is None:
                return {**info, "judge_status": "judge_unparsed", "passed": None, **keep}
            verdicts = values
            if keep:
                info.update(keep)
    else:
        max_tok = _judge_max_tokens(ctx, options, 1024)
        verdict_spec = options.get("verdict", {"format": "word", "pass": ["YES"], "fail": ["NO"]})
        prompts = [
            template.format(**base, rubric=_rubric_text(rubric), predicted_answer=answer)
            for rubric in rubrics
        ]
        outputs, extra_meta = _call_prompts(ctx, prompts, task_id, max_tok, images=judge_imgs)
        is_parallel = isinstance(outputs, list)
        for i, out in enumerate(outputs):
            text = out.pop("judge_text", None)
            if keep_judge and text is not None:
                judge_texts.append(text)
            info = _merge_judge_info(info, out)
            if out.get("judge_truncated") or out.get("judge_status") != "judge_response":
                if is_parallel:
                    info = _merge_remaining_cost(info, outputs[i + 1:], extra_meta)
                status = "judge_truncated" if out.get("judge_truncated") else info.get("judge_status")
                keep = {"judge_response": "\n---\n".join(judge_texts)} if (keep_judge and judge_texts) else {}
                return {**info, "judge_status": status, "passed": None, "rubric_items_judged": i, **keep}
            verdict = parse(text, verdict_spec)
            if verdict is None:
                if is_parallel:
                    info = _merge_remaining_cost(info, outputs[i + 1:], extra_meta)
                keep = {"judge_response": "\n---\n".join(judge_texts)} if (keep_judge and judge_texts) else {}
                return {**info, "judge_status": "judge_unparsed", "passed": None, "rubric_items_judged": i, **keep}
            verdicts.append(verdict)
        if extra_meta:
            info.update(extra_meta)
        if keep_judge and judge_texts:
            info["judge_response"] = "\n---\n".join(judge_texts)

    weights = [_rubric_weight(r) for r in rubrics]
    gained = sum(w for w, v in zip(weights, verdicts) if v)
    pos_total = sum(w for w in weights if w > 0)
    if pos_total > 0:
        raw_score = max(0.0, gained / pos_total)
        total_weight = pos_total
    else:
        neg_total = sum(-w for w in weights if w < 0)
        raw_score = max(0.0, 1.0 + (gained / neg_total if neg_total > 0 else 0.0))
        total_weight = neg_total
    threshold = float(options.get("threshold", 1.0))
    return {
        **info,
        "judge_status": "judge_response",
        "rubric_satisfied": sum(1 for v in verdicts if v),
        "rubric_items": len(rubrics),
        "score": round(raw_score, 6),
        "rubric_score": float(raw_score),
        "rubric_gained_weight": float(gained),
        "rubric_total_weight": float(total_weight),
        "rubric_threshold": threshold,
        "metric_kind": "rubric",
        "passed": raw_score >= threshold,
    }


def pairwise_judge(answer: str, reference: dict, payload: dict, options: dict, ctx, task_id: str, template: str,
                   *, images: list[bytes] | None = None) -> dict:
    """The answer against a reference deliverable (``baseline``, default ``reference.answer``: an expert's work).
    The template names ``{response_a}`` and ``{response_b}`` (plus ``fields``); the judge prefers A, B or TIE
    (``verdict``: word by default, or json / field with ``a`` / ``b`` / ``tie`` word lists). Each pair is judged in
    both orders unless ``orders`` is "one", cancelling position bias. A win scores 1, a tie 0.5, averaged over the
    orders; passed when the score reaches ``threshold`` (default 0.5: at least as good as the baseline).
    Records ``position_consistent`` and ``position_bias_detected``; when ``strict_consistency`` is true, flipped
    verdicts (candidate wins in one order, baseline in the other) return ``passed: None`` (unscored) instead of 0.5."""
    if not answer.strip():
        return {"passed": False, "score": 0.0, "metric_kind": "pairwise", "judge_status": "empty_answer"}
    baseline = _lookup(options.get("baseline", "reference.answer"), payload, reference, answer)
    if not baseline.strip():
        raise ValueError(f"{task_id}: pairwise-judge needs a baseline ({options.get('baseline', 'reference.answer')})")
    base = {name: _lookup(path, payload, reference, answer)
            for name, path in options.get("fields", {"question": "payload.question"}).items()}
    judge_imgs = images if options.get("include_images") else None
    keep_judge = _keep_answers(ctx)
    orders = [("candidate", "baseline")] + ([("baseline", "candidate")] if options.get("orders", "both") == "both" else [])
    texts, verdicts, raw_choices, judge_texts, info = {"candidate": answer, "baseline": baseline}, [], [], [], {}
    max_tok = _judge_max_tokens(ctx, options, 2048)
    verdict_spec = options.get("verdict", {})
    prompts = [
        template.format(**base, response_a=texts[first], response_b=texts[second])
        for first, second in orders
    ]
    outputs, extra_meta = _call_prompts(ctx, prompts, task_id, max_tok, images=judge_imgs)
    is_parallel = isinstance(outputs, list)
    for i, ((first, second), out) in enumerate(zip(orders, outputs)):
        text = out.pop("judge_text", None)
        if keep_judge and text is not None:
            judge_texts.append(text)
        info = _merge_judge_info(info, out)
        if out.get("judge_truncated") or out.get("judge_status") != "judge_response":
            if is_parallel:
                info = _merge_remaining_cost(info, outputs[i + 1:], extra_meta)
            status = "judge_truncated" if out.get("judge_truncated") else info.get("judge_status")
            keep = {"judge_response": "\n---\n".join(judge_texts)} if (keep_judge and judge_texts) else {}
            return {**info, "judge_status": status, "passed": None, "pairwise_orders_judged": i, **keep}
        choice = parse_preference(text, verdict_spec)
        if choice is None:
            if is_parallel:
                info = _merge_remaining_cost(info, outputs[i + 1:], extra_meta)
            keep = {"judge_response": "\n---\n".join(judge_texts)} if (keep_judge and judge_texts) else {}
            return {**info, "judge_status": "judge_unparsed", "passed": None, "pairwise_orders_judged": i, **keep}
        raw_choices.append(choice)
        winner = "tie" if choice == "TIE" else (first if choice == "A" else second)
        verdicts.append(winner)
    if extra_meta:
        info.update(extra_meta)
    if keep_judge and judge_texts:
        info["judge_response"] = "\n---\n".join(judge_texts)
    position_consistent = len(set(verdicts)) == 1
    position_bias_detected = len(verdicts) == 2 and set(verdicts) == {"candidate", "baseline"}
    score = sum(1.0 if v == "candidate" else 0.5 if v == "tie" else 0.0 for v in verdicts) / len(verdicts)
    if position_bias_detected and options.get("strict_consistency"):
        return {**info, "judge_status": "judge_position_bias", "pairwise_winners": verdicts,
                "pairwise_raw_choices": raw_choices, "position_consistent": False,
                "position_bias_detected": True, "score": None, "metric_kind": "pairwise", "passed": None}
    return {**info, "judge_status": "judge_response", "pairwise_winners": verdicts,
            "pairwise_raw_choices": raw_choices, "position_consistent": position_consistent,
            "position_bias_detected": position_bias_detected, "score": round(score, 6),
            "metric_kind": "pairwise", "passed": score >= float(options.get("threshold", 0.5))}
