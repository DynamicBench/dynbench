"""Persistent candidate registry: one JSON file per candidate plus an append-only event log."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from ..core.io import write_json

STATUSES = ("registered", "inspected", "mapped", "converted", "checked", "staged",
            "needs_review", "rejected", "integrated")
SAFE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,80}")


def candidate_id(source: str, identifier: str) -> str:
    """Stable id from where the candidate lives: hf:lab/Name -> hf-lab-name."""
    prefix = {"huggingface": "hf", "github": "gh"}.get(source, re.sub(r"[^a-z0-9]", "", source.lower())[:8] or "src")
    slug = re.sub(r"[^a-z0-9]+", "-", identifier.lower()).strip("-")[:70]
    return f"{prefix}-{slug}"


class Registry:
    def __init__(self, state_dir: Path):
        self.root = Path(state_dir) / "intake"
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, cid: str) -> Path:
        if not SAFE.fullmatch(cid):
            raise ValueError(f"invalid candidate id {cid!r}")
        return self.root / "candidates" / f"{cid}.json"

    def get(self, cid: str) -> dict:
        path = self._path(cid)
        if not path.exists():
            raise ValueError(f"unknown candidate {cid}")
        return json.loads(path.read_text(encoding="utf-8"))

    def exists(self, cid: str) -> bool:
        return self._path(cid).exists()

    def all(self, status: str | None = None) -> list[dict]:
        folder = self.root / "candidates"
        rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))] if folder.exists() else []
        return [r for r in rows if status is None or r["status"] == status]

    def register(self, *, source: str, identifier: str, location: str, url: str | None = None,
                 license: str | None = None, kind_guess: str | None = None, note: str = "") -> dict:
        cid = candidate_id(source, identifier)
        if self.exists(cid):
            return self.get(cid)
        record = {"candidate_id": cid, "source": source, "identifier": identifier, "location": location,
                  "url": url, "license": license, "kind_guess": kind_guess, "status": "registered",
                  "history": [], "artifacts": {}}
        return self.update(record, "registered", note=note or "registered")

    def update(self, record: dict, status: str, *, note: str = "", **artifacts) -> dict:
        if status not in STATUSES:
            raise ValueError(f"unknown intake status {status}")
        event = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "status": status, "note": note[:500]}
        record = {**record, "status": status, "history": [*record.get("history", []), event],
                  "artifacts": {**record.get("artifacts", {}), **artifacts}}
        write_json(self._path(record["candidate_id"]), record)
        with (self.root / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"candidate_id": record["candidate_id"], **event}, ensure_ascii=False) + "\n")
        return record

    def summary(self) -> dict:
        counts: dict[str, int] = {}
        for row in self.all():
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        return {"candidates": sum(counts.values()), "by_status": counts}
