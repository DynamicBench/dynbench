"""Pointer-only errata and acceleration ledgers, shared by the site feeds and the Hugging Face exporter.

``configs/benchmarks/errata.json`` and ``configs/benchmarks/acceleration.json`` are curated by maintainers and
read by two writers: ``dynbench publish export-hf`` (``publishing/hf_export.py``) and the site feeds
(``feeds.py`` via ``scripts/site/site_sync.py`` and ``dynbench console``). Both use the loaders below, so the two
outputs can never disagree about what a valid ledger record is.

Guarantees (G2 and G7 of the WebUI benchmarks spec):

- every ledger record declares ``pointer_only: true``;
- no record, and no feed built from one, carries a raw-payload key such as ``prompt`` or ``question``;
- the optional ``task_refs`` list holds task ids only (``TASK_REF_RE``), never free text.

Standard library only and loadable by file path (``site_sync.py`` runs before the package is installed).
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Callable, Iterable

ERRATA_SCHEMA = "dynbench-errata/v1"
ACCELERATION_SCHEMA = "dynbench-acceleration/v1"
GLOBAL_TARGET = "*"
TASK_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$")
TASK_REF_DISPOSITIONS = frozenset({"excluded", "regraded", "fixed"})

DEFAULT_ERRATA_REL = Path("configs/benchmarks/errata.json")
DEFAULT_ACCELERATION_REL = Path("configs/benchmarks/acceleration.json")

ERRATA_REQUIRED_KEYS = (
    "id",
    "benchmark_ids",
    "defect_category",
    "severity",
    "fix_commit_sha",
    "fixed_at",
    "root_cause",
    "resolution",
    "verification_evidence",
)
ACCELERATION_REQUIRED_KEYS = (
    "id",
    "title",
    "component",
    "benchmark_ids",
    "optimization_category",
    "commit_shas",
    "verified_at",
    "baseline_summary",
    "optimization_summary",
    "measured_speedup",
    "equivalence_proof",
)
# Free-text fields of a ledger record; an optional ``leak_scan`` callback is run over each of them.
ERRATA_TEXT_KEYS = ("root_cause", "resolution", "verification_evidence")
ACCELERATION_TEXT_KEYS = ("title", "baseline_summary", "optimization_summary", "measured_speedup", "equivalence_proof")

# Keys that only ever hold upstream task content. A public table or site feed containing one is refused.
FORBIDDEN_PAYLOAD_KEYS = frozenset({
    "prompt",
    "question",
    "reference_answer",
    "gold_answer",
    "raw_response",
    "answer_text",
    "raw_payload",
    "expected_output",
})
_FORBIDDEN_PAYLOAD_KEYS = FORBIDDEN_PAYLOAD_KEYS  # historical name used by publishing/hf_export.py


class LedgerError(ValueError):
    """An errata/acceleration ledger (or a feed built from one) failed validation."""


def find_payload_keys(obj: Any, path: str = "$") -> list[str]:
    """JSON paths of every forbidden raw-payload key under ``obj`` (empty when clean)."""
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            here = f"{path}.{key}"
            if str(key) in FORBIDDEN_PAYLOAD_KEYS:
                found.append(here)
            found.extend(find_payload_keys(value, here))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(find_payload_keys(item, f"{path}[{idx}]"))
    return found


def check_payload_keys(obj: Any, *, table: str) -> None:
    """Raise ``ValueError`` when ``obj`` contains a forbidden raw-payload key anywhere (depth-first order)."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key) in FORBIDDEN_PAYLOAD_KEYS:
                raise ValueError(
                    f"Privacy/leak check failed for table {table!r}: forbidden raw-payload key {key!r}"
                )
            check_payload_keys(value, table=table)
    elif isinstance(obj, list):
        for item in obj:
            check_payload_keys(item, table=table)


def _read_ledger(path: Path, schema: str, label: str) -> dict:
    if not path.is_file():
        raise LedgerError(f"{label} ledger not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != schema:
        found = data.get("schema") if isinstance(data, dict) else None
        raise LedgerError(f"Unsupported {label.lower()} schema: {found!r} (expected {schema!r})")
    if not isinstance(data.get("records") or [], list):
        raise LedgerError(f"{label} ledger {path.name}: records must be a list")
    return data


def _validate_common(
    rec: Any,
    *,
    label: str,
    required: Iterable[str],
    text_keys: Iterable[str],
    leak_scan: Callable[[str], list[str]] | None,
) -> dict:
    if not isinstance(rec, dict):
        raise LedgerError(f"{label} record must be an object, got {type(rec).__name__}")
    rid = rec.get("id")
    if rec.get("pointer_only") is not True:
        raise LedgerError(f"{label} record {rid!r} must declare pointer_only: true")
    missing = [k for k in required if k not in rec]
    if missing:
        raise LedgerError(f"{label} record {rid!r} lacks required keys {missing}")
    ids = rec.get("benchmark_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
        raise LedgerError(f"{label} record {rid!r}: benchmark_ids must be a non-empty list of ids")
    hits = find_payload_keys(rec)
    if hits:
        raise LedgerError(f"{label} record {rid!r} carries forbidden raw-payload keys {hits}")
    if leak_scan is not None:
        for key in text_keys:
            found = leak_scan(str(rec.get(key) or ""))
            if found:
                raise LedgerError(f"{label} record {rid!r} field {key!r} fails the leak scan: {', '.join(found)}")
    return copy.deepcopy(rec)


def _validate_task_refs(rec: dict) -> None:
    refs = rec.get("task_refs")
    if refs is None:
        return
    if not isinstance(refs, list):
        raise LedgerError(f"Errata record {rec.get('id')!r}: task_refs must be a list")
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) - {"task_id", "disposition"}:
            raise LedgerError(f"Errata record {rec.get('id')!r}: task_refs entries are {{task_id, disposition}} only")
        task_id = ref.get("task_id")
        if not isinstance(task_id, str) or not TASK_REF_RE.match(task_id):
            raise LedgerError(f"Errata record {rec.get('id')!r}: task_refs task_id {task_id!r} is not a task id")
        if ref.get("disposition") not in TASK_REF_DISPOSITIONS:
            raise LedgerError(
                f"Errata record {rec.get('id')!r}: task_refs disposition must be one of {sorted(TASK_REF_DISPOSITIONS)}"
            )


def read_errata_file(path: Path, *, leak_scan: Callable[[str], list[str]] | None = None) -> list[dict]:
    """Validated errata records from ``path``, sorted by ``(fixed_at, id)``; raises :class:`LedgerError`."""
    data = _read_ledger(Path(path), ERRATA_SCHEMA, "Errata")
    out = []
    for rec in data.get("records") or []:
        clean = _validate_common(rec, label="Errata", required=ERRATA_REQUIRED_KEYS, text_keys=ERRATA_TEXT_KEYS,
                                 leak_scan=leak_scan)
        _validate_task_refs(clean)
        out.append(clean)
    out.sort(key=lambda r: (str(r["fixed_at"]), str(r["id"])))
    return out


def read_acceleration_file(path: Path, *, leak_scan: Callable[[str], list[str]] | None = None) -> list[dict]:
    """Validated acceleration records from ``path``, sorted by ``(verified_at, id)``; raises :class:`LedgerError`."""
    data = _read_ledger(Path(path), ACCELERATION_SCHEMA, "Acceleration")
    out = []
    for rec in data.get("records") or []:
        clean = _validate_common(rec, label="Acceleration", required=ACCELERATION_REQUIRED_KEYS,
                                 text_keys=ACCELERATION_TEXT_KEYS, leak_scan=leak_scan)
        shas = clean.get("commit_shas")
        if not isinstance(shas, list) or not all(isinstance(s, str) for s in shas):
            raise LedgerError(f"Acceleration record {clean.get('id')!r}: commit_shas must be a list of strings")
        if clean.get("metrics") is not None and not isinstance(clean["metrics"], dict):
            raise LedgerError(f"Acceleration record {clean.get('id')!r}: metrics must be an object")
        out.append(clean)
    out.sort(key=lambda r: (str(r["verified_at"]), str(r["id"])))
    return out


def load_errata(
    root: Path,
    *,
    missing_ok: bool = False,
    leak_scan: Callable[[str], list[str]] | None = None,
) -> list[dict]:
    """Errata records of the repository at ``root`` (``[]`` when absent and ``missing_ok``)."""
    path = Path(root) / DEFAULT_ERRATA_REL
    if missing_ok and not path.is_file():
        return []
    return read_errata_file(path, leak_scan=leak_scan)


def load_acceleration(
    root: Path,
    *,
    missing_ok: bool = False,
    leak_scan: Callable[[str], list[str]] | None = None,
) -> list[dict]:
    """Acceleration records of the repository at ``root`` (``[]`` when absent and ``missing_ok``)."""
    path = Path(root) / DEFAULT_ACCELERATION_REL
    if missing_ok and not path.is_file():
        return []
    return read_acceleration_file(path, leak_scan=leak_scan)


def by_catalog_id(records: Iterable[dict], key: str = "benchmark_ids") -> dict[str, list[dict]]:
    """Records grouped by the catalog ids they name; global records (``"*"``) go under :data:`GLOBAL_TARGET`."""
    out: dict[str, list[dict]] = {}
    for rec in records:
        for bid in rec.get(key) or []:
            out.setdefault(str(bid), []).append(rec)
    return out


def errata_kind(category: str) -> str:
    """Coarse public class of an errata ``defect_category``: upstream_defect | environment | dynbench_fix."""
    cat = str(category or "")
    if cat == "upstream_dataset_defect" or cat.startswith("upstream_"):
        return "upstream_defect"
    if cat.startswith(("environment_", "host_", "modality_")) or cat == "environment":
        return "environment"
    return "dynbench_fix"  # grader_*, *_alignment and anything else DynBench fixed in its own code


def speedup_x(rec: dict) -> float | None:
    """The first ``*_speedup_x`` metric of an acceleration record (in key order), or None."""
    for key, value in (rec.get("metrics") or {}).items():
        if str(key).endswith("_speedup_x") and isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def accel_counts_for_entry(rec: dict) -> bool:
    """Whether a per-benchmark acceleration record is verified enough to advance the ``optimized`` stage."""
    return rec.get("zero_leak_verified") is True and bool(str(rec.get("equivalence_proof") or "").strip())
