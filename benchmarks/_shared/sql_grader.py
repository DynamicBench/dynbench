"""Shared containerized SQL execution grader (SQLite in-memory) for SQL benchmarks.

Runs inside ``dynbench/script-grader:lock``. Executes ``reference.schema_sql`` (optional setup
DDL/DML), runs the candidate SQL query, and compares the normalized result set (exact multiset
via ``collections.Counter`` when unordered) against ``reference.gold_sql`` or ``expected_rows``.
"""
from __future__ import annotations

import collections
import sqlite3
from typing import Any


def _norm_cell(val: Any) -> Any:
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        f = float(val)
        return int(f) if f.is_integer() else round(f, 6)
    return val


def _run_query(schema_sql: str, query: str) -> tuple[list[tuple[Any, ...]] | None, str | None]:
    conn = sqlite3.connect(":memory:")
    try:
        if schema_sql.strip():
            conn.executescript(schema_sql)
        cur = conn.execute(query)
        rows = [tuple(_norm_cell(c) for c in r) for r in cur.fetchall()]
        return rows, None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    sql = (answer or "").strip()
    if not sql:
        return {"passed": False, "score": 0.0, "detail": {"reason": "empty SQL"}}
    schema_sql = str(reference.get("schema_sql") or "")
    ordered = bool(reference.get("ordered", False))

    got, err = _run_query(schema_sql, sql)
    if err is not None:
        return {"passed": False, "score": 0.0, "detail": {"reason": f"candidate SQL error: {err}"}}

    if reference.get("gold_sql"):
        exp, exp_err = _run_query(schema_sql, str(reference["gold_sql"]))
        if exp_err is not None:
            raise RuntimeError(f"gold SQL error: {exp_err}")
    elif reference.get("expected_rows") is not None:
        exp = [tuple(_norm_cell(c) for c in r) for r in reference["expected_rows"]]
    else:
        raise RuntimeError("no gold_sql or expected_rows provided")

    assert got is not None and exp is not None
    passed = (got == exp) if ordered else (collections.Counter(got) == collections.Counter(exp))
    return {
        "passed": passed,
        "score": 1.0 if passed else 0.0,
        "detail": {"got_rows": len(got), "expected_rows": len(exp), "ordered": ordered},
    }
