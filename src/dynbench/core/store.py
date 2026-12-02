from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .io import canonical, digest, now


class AuditStore:
    """Append-only local governance records, independent of the evaluation DB schema."""
    def __init__(self, state_dir: Path):
        state_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(state_dir / "maintenance.sqlite", timeout=30)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("""CREATE TABLE IF NOT EXISTS audit (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
            entity_id TEXT NOT NULL, content_hash TEXT NOT NULL, record TEXT NOT NULL,
            UNIQUE(kind, entity_id, content_hash))""")

    def close(self):
        self.db.close()

    def append(self, kind: str, entity_id: str, body: dict) -> dict:
        if {"record_id", "recorded_at"} & body.keys():
            raise ValueError("Audit metadata is managed by the store")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            previous = self.db.execute("SELECT record FROM audit WHERE kind=? AND entity_id=? ORDER BY sequence DESC LIMIT 1",
                                       (kind, entity_id)).fetchone()
            if previous:
                prior = json.loads(previous[0])
                if {k: v for k, v in prior.items() if k not in {"record_id", "recorded_at"}} == body:
                    self.db.commit()
                    return prior
            content_hash = digest([body, json.loads(previous[0])["record_id"] if previous else None])
            record = {**body, "record_id": digest([kind, entity_id, content_hash]), "recorded_at": now()}
            self.db.execute("INSERT INTO audit(kind,entity_id,content_hash,record) VALUES(?,?,?,?)",
                            (kind, entity_id, content_hash, canonical(record)))
            self.db.commit()
            return record
        except BaseException:
            self.db.rollback()
            raise

    def latest(self, kind: str, entity_id: str) -> dict | None:
        row = self.db.execute("SELECT record FROM audit WHERE kind=? AND entity_id=? ORDER BY sequence DESC LIMIT 1",
                              (kind, entity_id)).fetchone()
        return json.loads(row[0]) if row else None

    def records(self, kind: str, *, latest_only: bool = True) -> list[dict]:
        rows = self.db.execute("SELECT entity_id,record FROM audit WHERE kind=? ORDER BY sequence", (kind,))
        if latest_only:
            return list({key: json.loads(value) for key, value in rows}.values())
        return [json.loads(value) for _, value in rows]
