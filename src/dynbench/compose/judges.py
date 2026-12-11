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


def _resolve_judge_workers(ctx, count: int) -> int:
    """Resolve bounded intra-task judge concurrency from ``ctx.options`` (default 1 = sequential)."""
    if count <= 1:
        return 1
    opts = getattr(ctx, "options", None)
    if not isinstance(opts, dict):
        return 1
    raw = opts.get("rubric_jobs")
    if raw is None:
        raw = opts.get("grade_jobs")
    if raw is None:
        return 1
    try:
        workers = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(1, min(8, count, workers))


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


def _value(text: str, verdict: dict) -> str | None:
    """The verdict word of a json / field / word format reply, upper-cased; None when absent."""
    fmt = verdict.get("format", "letter")
    if fmt == "json":
        value = None
        field = verdict.get("field", "verdict")
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I).strip()
        # Retry with invalid JSON backslashes (e.g., LaTeX `\(`, `\[`, `\alpha` inside `"reason"`) escaped.
        variants = [cleaned]
        repaired = re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", cleaned)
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


def call(ctx, prompt: str, task_id: str, max_tokens: int = 2048, *, images: list[bytes] | None = None) -> dict:
    """One judge request (text or multimodal MLLM when ``images`` are provided); never raises on model errors."""
    from ..adapters.models.api import ModelError
    from .assets import content as build_content
    if ctx.judge is None:
        return {"judge_status": "judge_not_configured", "passed": None}
    spec = TaskSpec(prompt_template="{question}", max_output_tokens=max(max_tokens, ctx.max_output_tokens),
                    grader="judge-call")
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
    return {**info, "judge_status": "judge_response", "judge_text": response.text,
            "judge_truncated": response.finish_reason in TRUNCATED,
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
    out = call(ctx, prompt, task_id, int(options.get("max_tokens", 2048)), images=judge_imgs)
    text = out.pop("judge_text", None)
    if out.get("judge_status") != "judge_response":
        return out
    if out.get("judge_truncated"):
        return {**out, "passed": None}
    verdict = parse(text, options.get("verdict", {"format": "letter"}))
    return {**out, "judge_status": "judge_response" if verdict is not None else "judge_unparsed", "passed": verdict}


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


def rubric_judge(answer: str, reference: dict, payload: dict, options: dict, ctx, task_id: str, template: str,
                 *, images: list[bytes] | None = None) -> dict:
    """``reference.rubrics``: [{"text", "weight"?}] or strings. ``mode``: per-item (one request each, verdict per
    item) or batch (one request, a JSON list of booleans). Passed when the weighted share of satisfied items reaches
    ``threshold`` (default 1.0: all). Negative weights are penalties (an item the answer must not satisfy)."""
    text_key = str(options.get("text_key") or "text")
    weight_key = str(options.get("weight_key") or "weight")
    rubrics = [r if isinstance(r, dict) else {text_key: r} for r in reference.get("rubrics", [])]
    if not rubrics:
        raise ValueError(f"{task_id}: rubric-judge needs reference.rubrics")
    if not answer.strip():
        return {"passed": False, "score": 0.0, "judge_status": "empty_answer"}
    base = {name: _lookup(path, payload, reference, answer)
            for name, path in options.get("fields", {"question": "payload.question"}).items()}
    judge_imgs = images if options.get("include_images") else None
    verdicts, info = [], {}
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
        listing = "\n".join(f"{i + 1}. {_rubric_text(r)}" for i, r in enumerate(rubrics))
        out = call(ctx, template.format(**base, rubric=listing, predicted_answer=answer), task_id,
                   int(options.get("max_tokens", 4096)), images=judge_imgs)
        text = out.pop("judge_text", None)
        info = out
        if out.get("judge_status") != "judge_response" or out.get("judge_truncated"):
            return {**out, "passed": None}
        match = re.search(r"\[[^\[\]]*\]", text or "")
        try:
            values = json.loads(match.group(0)) if match else None
        except ValueError:
            values = None
        if not isinstance(values, list) or len(values) != len(rubrics) or not all(isinstance(v, bool) for v in values):
            return {**info, "judge_status": "judge_unparsed", "passed": None}
        verdicts = values
    else:
        max_tok = int(options.get("max_tokens", 1024))
        verdict_spec = options.get("verdict", {"format": "word", "pass": ["YES"], "fail": ["NO"]})
        workers = _resolve_judge_workers(ctx, len(rubrics))
        if workers > 1:
            wall_started = time.time()
            prompts = [
                template.format(**base, rubric=_rubric_text(rubric), predicted_answer=answer)
                for rubric in rubrics
            ]
            with ThreadPoolExecutor(max_workers=workers) as ex:
                raw_outputs = list(
                    ex.map(
                        lambda item: call(ctx, item[1], f"{task_id}#{item[0]}", max_tok, images=judge_imgs),
                        enumerate(prompts),
                    )
                )
            for i, out in enumerate(raw_outputs):
                text = out.pop("judge_text", None)
                info = _merge_judge_info(info, out)
                if out.get("judge_status") != "judge_response" or out.get("judge_truncated"):
                    return {**info, "passed": None, "rubric_items_judged": i}
                verdict = parse(text, verdict_spec)
                if verdict is None:
                    return {**info, "judge_status": "judge_unparsed", "passed": None, "rubric_items_judged": i}
                verdicts.append(verdict)
            info["judge_wall_latency_s"] = round(time.time() - wall_started, 2)
            info["judge_parallel_workers"] = workers
        else:
            for i, rubric in enumerate(rubrics):
                out = call(ctx, template.format(**base, rubric=_rubric_text(rubric), predicted_answer=answer), f"{task_id}#{i}",
                           max_tok, images=judge_imgs)
                text = out.pop("judge_text", None)
                info = _merge_judge_info(info, out)
                if out.get("judge_status") != "judge_response" or out.get("judge_truncated"):
                    return {**info, "passed": None, "rubric_items_judged": i}
                verdict = parse(text, verdict_spec)
                if verdict is None:
                    return {**info, "judge_status": "judge_unparsed", "passed": None, "rubric_items_judged": i}
                verdicts.append(verdict)
    weights = [_rubric_weight(r) for r in rubrics]
    gained = sum(w for w, v in zip(weights, verdicts) if v and w > 0) + sum(w for w, v in zip(weights, verdicts) if v and w < 0)
    total = sum(w for w in weights if w > 0) or 1.0
    score = max(0.0, gained / total)
    return {**info, "judge_status": "judge_response", "rubric_satisfied": sum(1 for v in verdicts if v),
            "rubric_items": len(rubrics), "score": round(score, 6), "metric_kind": "rubric",
            "passed": score >= float(options.get("threshold", 1.0))}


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
    orders = [("candidate", "baseline")] + ([("baseline", "candidate")] if options.get("orders", "both") == "both" else [])
    texts, verdicts, raw_choices, info = {"candidate": answer, "baseline": baseline}, [], [], {}
    max_tok = int(options.get("max_tokens", 2048))
    verdict_spec = options.get("verdict", {})
    workers = _resolve_judge_workers(ctx, len(orders))
    if workers > 1:
        wall_started = time.time()
        prompts = [
            template.format(**base, response_a=texts[first], response_b=texts[second])
            for first, second in orders
        ]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            raw_outputs = list(
                ex.map(
                    lambda item: call(ctx, item[1], f"{task_id}#{item[0]}", max_tok, images=judge_imgs),
                    enumerate(prompts),
                )
            )
        for i, ((first, second), out) in enumerate(zip(orders, raw_outputs)):
            text = out.pop("judge_text", None)
            info = _merge_judge_info(info, out)
            if out.get("judge_status") != "judge_response" or out.get("judge_truncated"):
                return {**info, "passed": None, "pairwise_orders_judged": i}
            choice = parse_preference(text, verdict_spec)
            if choice is None:
                return {**info, "judge_status": "judge_unparsed", "passed": None, "pairwise_orders_judged": i}
            raw_choices.append(choice)
            winner = "tie" if choice == "TIE" else (first if choice == "A" else second)
            verdicts.append(winner)
        info["judge_wall_latency_s"] = round(time.time() - wall_started, 2)
        info["judge_parallel_workers"] = workers
    else:
        for i, (first, second) in enumerate(orders):
            out = call(ctx, template.format(**base, response_a=texts[first], response_b=texts[second]), f"{task_id}#{i}",
                       max_tok, images=judge_imgs)
            text = out.pop("judge_text", None)
            info = _merge_judge_info(info, out)
            if out.get("judge_status") != "judge_response" or out.get("judge_truncated"):
                return {**info, "passed": None, "pairwise_orders_judged": i}
            choice = parse_preference(text, verdict_spec)
            if choice is None:
                return {**info, "judge_status": "judge_unparsed", "passed": None, "pairwise_orders_judged": i}
            raw_choices.append(choice)
            winner = "tie" if choice == "TIE" else (first if choice == "A" else second)
            verdicts.append(winner)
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
