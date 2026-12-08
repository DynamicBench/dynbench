from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from ..core.io import canonical


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        try:
            self.db.execute("PRAGMA foreign_keys = ON")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (version INTEGER NOT NULL);
                INSERT INTO meta SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM meta);
                CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, manifest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id),
                    model_id TEXT NOT NULL, task_id TEXT NOT NULL, slot INTEGER NOT NULL,
                    sequence INTEGER NOT NULL, record TEXT NOT NULL,
                    UNIQUE(run_id, model_id, task_id, slot, sequence)
                );
                CREATE TABLE IF NOT EXISTS scores (
                    score_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
                    record TEXT NOT NULL
                );
            """)
            if self.db.execute("SELECT version FROM meta").fetchone()[0] != 1:
                raise ValueError("Unsupported local database version")
        except BaseException:
            self.db.close()
            raise

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    def create_run(self, run_id: str, manifest: dict) -> dict:
        existing = self.db.execute("SELECT manifest FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if existing:
            previous = json.loads(existing[0])
            if previous["fingerprint"] != manifest["fingerprint"]:
                raise ValueError("Run ID already exists with different suite/protocol/panel/config; use a new run ID")
            return previous
        with self.db:
            self.db.execute("INSERT INTO runs VALUES (?, ?)", (run_id, canonical(manifest)))
        return manifest

    def run(self, run_id: str) -> dict:
        row = self.db.execute("SELECT manifest FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            raise ValueError("Unknown run ID")
        return json.loads(row[0])

    def add_attempt(self, record: dict) -> None:
        with self.db:
            self.db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (record["attempt_id"], record["run_id"], record["model_id"], record["task_id"],
                             record["slot"], record["sequence"], canonical(record)))

    def add_score(self, score_id: str, attempt_id: str, record: dict) -> None:
        with self.db:
            self.db.execute("INSERT INTO scores VALUES (?, ?, ?)", (score_id, attempt_id, canonical(record)))

    def latest(self, run_id: str) -> dict[tuple[str, str, int], dict]:
        result = {}
        for row in self.db.execute("SELECT record FROM attempts WHERE run_id = ? ORDER BY sequence", (run_id,)):
            record = json.loads(row[0])
            result[(record["model_id"], record["task_id"], record["slot"])] = record
        return result

    def latest_scores(self, run_id: str) -> dict[str, dict]:
        result = {}
        for attempt_id, record in self.db.execute(
            "SELECT s.attempt_id, s.record FROM scores s JOIN attempts a ON a.attempt_id = s.attempt_id "
            "WHERE a.run_id = ? ORDER BY s.rowid", (run_id,)
        ):
            result[attempt_id] = json.loads(record)
        return result

