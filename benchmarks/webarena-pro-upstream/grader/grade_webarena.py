"""Official upstream Tier-0 deterministic DAG grader for WebArena-Pro.

Reads JSON from stdin:
    {"eval": <upstream task eval dict>, "answer": <bounded string>, "sites": [<site>, ...]}

Strips every non-Tier-0 strategy (never invokes LLM judges or browser event logs),
evaluates the DAG with upstream ``webarena_pro_core.eval.dag.DAGEvaluator``
(``backend_state`` + ``answer_match``) against live ``WP_<SITE>_URL`` containers
authenticated with ``WP_EVAL_TOKEN``, and prints a single JSON result line to stdout.
"""
from __future__ import annotations

import copy
import json
import sys
from typing import Any

ALLOWED_TIER0_TYPES = frozenset({"backend_state", "answer_match"})


def _strip_to_tier0(eval_spec: dict[str, Any]) -> dict[str, Any]:
    """Keep ONLY deterministic Tier-0 backend_state/answer_match strategies on every node.

    Preserves each strategy's original ``trust`` policy (e.g. ``"pass_only"``) so
    multi-strategy Tier-0 nodes fall through a failed first strategy to alternative
    Tier-0 strategies. Because all Tier-1/Tier-2 strategies are stripped, upstream
    ``TieredRubricEvaluator`` returns deterministic FAIL (``last_concrete``) if all
    Tier-0 strategies fail, with zero LLM escalation.
    """
    cleaned = copy.deepcopy(eval_spec)
    nodes = cleaned.get("nodes") or []
    out_nodes: list[dict[str, Any]] = []
    for node in nodes:
        n = dict(node)
        if n.get("type") == "tiered":
            cfg = dict(n.get("eval_config") or {})
            t0 = [
                s
                for s in (cfg.get("strategies") or [])
                if s.get("tier") == 0 and s.get("type") in ALLOWED_TIER0_TYPES
            ]
            if not t0:
                raise ValueError(f"node {n.get('id')!r} has no deterministic Tier-0 backend_state/answer_match strategy")
            cfg["strategies"] = list(t0)
            n["eval_config"] = cfg
        elif n.get("type") not in ALLOWED_TIER0_TYPES:
            raise ValueError(f"unsupported non-Tier-0 node type: {n.get('type')!r}")
        out_nodes.append(n)
    cleaned["nodes"] = out_nodes
    return cleaned


def grade_payload(payload: dict[str, Any]) -> dict[str, Any]:
    # Register all built-in upstream Tier-0 evaluators (backend_state, answer_match, tiered).
    import webarena_pro_core.eval.answer_match  # noqa: F401
    import webarena_pro_core.eval.backend_state  # noqa: F401
    import webarena_pro_core.eval.tiered  # noqa: F401
    from webarena_pro_core.eval.dag import DAGEvaluator, EvalContext, EvalDAG, EvalNode

    eval_spec = payload.get("eval")
    if not isinstance(eval_spec, dict):
        raise ValueError("missing eval dict")
    answer = str(payload.get("answer") or "").strip()
    t0_spec = _strip_to_tier0(eval_spec)

    dag = EvalDAG(
        operator=str(t0_spec.get("operator") or "AND"),
        scoring=str(t0_spec.get("scoring") or "partial"),
        nodes=[
            EvalNode(
                id=str(n["id"]),
                type=str(n["type"]),
                eval_config=dict(n.get("eval_config") or {}),
                depends_on=[str(d) for d in (n.get("depends_on") or [])],
                intent=str(n.get("intent") or ""),
            )
            for n in (t0_spec.get("nodes") or [])
        ],
    )

    sites = [str(s) for s in (payload.get("sites") or [])]
    last_action = f"send_msg_to_user({json.dumps(answer, ensure_ascii=False)})" if answer else ""
    ctx = EvalContext(
        last_action=last_action,
        task_config={"sites": sites, "website": sites[0] if sites else ""},
    )
    evaluator = DAGEvaluator(dag)
    score, node_results = evaluator.evaluate(ctx)

    any_inconclusive = False
    nodes_out: dict[str, dict[str, Any]] = {}
    for nid, nres in node_results.items():
        if isinstance(nres, dict):
            n_passed = bool(nres.get("passed", False))
            inconclusive = bool(nres.get("inconclusive", False))
            reason = str(nres.get("reason", ""))[:400]
        else:
            n_passed = bool(getattr(nres, "passed", False))
            inconclusive = bool(getattr(nres, "inconclusive", False))
            reason = str(getattr(nres, "reason", ""))[:400]
        if "all strategies inconclusive" in reason.lower():
            inconclusive = True
        if inconclusive:
            any_inconclusive = True
        nodes_out[str(nid)] = {
            "passed": n_passed,
            "inconclusive": inconclusive,
            "reason": reason,
        }

    # Binary pass requires every node (for AND) or at least one node (for OR) to pass, matching upstream DAG.
    if dag.operator.upper() == "OR":
        passed = any(v["passed"] for v in nodes_out.values()) if nodes_out else False
    else:
        passed = all(v["passed"] for v in nodes_out.values()) if nodes_out else False

    return {
        "passed": bool(passed),
        "score": round(float(score), 6),
        "inconclusive": any_inconclusive,
        "nodes": nodes_out,
    }


def main() -> None:
    raw = sys.stdin.read()
    payload = json.loads(raw)
    result = grade_payload(payload)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
