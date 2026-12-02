"""Convert pinned upstream rows into a staged benchmark (tasks.jsonl, source.json, catalog draft)."""
from __future__ import annotations

import json
from pathlib import Path

from ..core.io import file_digest
from .inspect import read_rows
from .mapping import check_mapping, read, select

MAX_ROW_FAILURE_SHARE = 0.05


def benchmark_id_for(candidate: dict) -> str:
    return candidate["candidate_id"].split("-", 1)[1][:60] + "-intake"


def _image_format(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    raise ValueError("unknown image format")


def convert(candidate: dict, inspection: dict, mapping: dict, store: Path, out_dir: Path,
            images_dir: Path | None = None) -> dict:
    mapping = check_mapping(mapping, inspection)
    meta = next(f for f in inspection["files"] if f["name"] == mapping["file"])
    path = store / meta["sha256"]
    if file_digest(path) != meta["sha256"]:
        raise ValueError(f"{mapping['file']} no longer matches its pinned sha256")
    benchmark_id = benchmark_id_for(candidate)
    records, failures = [], []
    for upstream, row in select(read_rows(path, mapping["file"]), mapping):
        if len(records) == mapping["selection"]["rows"]:
            break
        try:
            payload = {k: read(row, s) for k, s in mapping["payload"].items()}
            reference = {k: read(row, s) for k, s in mapping["reference"].items()}
            optional = {"test_imports"}  # may legitimately be empty
            if any(v in (None, "", []) for k, v in (*payload.items(), *reference.items()) if k not in optional):
                raise ValueError("empty value")
            if mapping["task_kind"] in ("mcq", "mcq-image") and not 2 <= len(payload["options"]) <= 10:
                raise ValueError("mcq needs 2 to 10 options")
            if mapping["task_kind"] == "mcq-image":
                pinned = []
                for n, (field, data) in enumerate(payload["images"], 1):
                    import hashlib
                    digest_ = hashlib.sha256(data).hexdigest()
                    fmt = _image_format(data)
                    target = (images_dir or store.parent.parent / "images") / f"{digest_}.{fmt}"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if not target.exists():
                        target.write_bytes(data)
                    pinned.append({"sha256": digest_, "label": n, "format": fmt, "field": field})
                payload["images"] = pinned
                payload["upstream_id"] = upstream
            if mapping["task_kind"] in ("code", "code-numpy"):
                payload["entry_point"] = str(payload["entry_point"])
                if f"def {payload['entry_point']}" not in payload["prompt"]:
                    # MBPP style: a description only; tell the model the name the hidden tests call.
                    payload["prompt"] = f"{payload['prompt']}\nName the function `{payload['entry_point']}`."
                if "test" in reference:
                    reference.setdefault("entry_point", payload["entry_point"])
                if "test_imports" in reference:
                    # MBPP keeps imports apart from the assert lines; the grader runs one list of statements.
                    reference["tests"] = list(reference.pop("test_imports")) + list(reference.get("tests", []))
                if "tests" in reference and not all(isinstance(t, str) for t in reference["tests"]):
                    raise ValueError("tests must be strings")
        except (KeyError, IndexError, TypeError, ValueError) as error:
            failures.append({"upstream_id": upstream, "error": f"{type(error).__name__}: {error}"[:200]})
            continue
        from .inspect import plain
        records.append({"task_id": f"{benchmark_id}:{upstream}", "benchmark_id": benchmark_id,
                        "source_revision": inspection["revision"], "payload": plain(payload) if mapping["task_kind"] != "mcq-image" else payload,
                        "reference": plain(reference)})
    tried = len(records) + len(failures)
    if not records or (tried and len(failures) / tried > MAX_ROW_FAILURE_SHARE):
        raise ValueError(f"{len(failures)} of {tried} rows failed the mapping (first: {failures[:3]})")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "tasks.jsonl").write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n"
                                                 for r in records), encoding="utf-8")
    source = {"benchmark_id": benchmark_id, "dataset": inspection["dataset"], "revision": inspection["revision"],
              "file": mapping["file"], "sha256": meta["sha256"], "license": inspection["license"],
              "selection": {**mapping["selection"], "filter": mapping.get("filter") or [],
                            "skipped_rows": failures[:50]},
              "mapping": mapping, "converted_by": "dynbench intake (declarative mapping)",
              **({"intake_images": {"id_field": mapping.get("id_field"),
                                    "image_fields": mapping["payload"]["images"]["image_fields"]}}
                 if mapping["task_kind"] == "mcq-image" else {}),
              "tasks_sha256": file_digest(out_dir / "tasks.jsonl"), "task_count": len(records)}
    (out_dir / "source.json").write_text(json.dumps(source, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                                         encoding="utf-8")
    return {"benchmark_id": benchmark_id, "tasks": len(records), "skipped": len(failures), "dir": str(out_dir)}


def catalog_entry(benchmark_id: str, out_dir: Path, root: Path, task_kind: str) -> dict:
    rel = out_dir.relative_to(root) if out_dir.is_relative_to(root) else out_dir
    return {"benchmark_id": benchmark_id, "task_kind": task_kind, "provenance": "upstream",
            "source": str(rel / "source.json"), "tasks": str(rel / "tasks.jsonl"),
            "default_limit": 10, "tags": ["upstream", "intake"]}
