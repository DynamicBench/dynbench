from __future__ import annotations

import sqlite3
import time
import tomllib
from contextlib import closing
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from pathlib import Path

from ..core.io import canonical


def amount(value: str | int | float) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Invalid price or budget") from None
    if not result.is_finite() or result < 0:
        raise ValueError("Price/budget must be finite and nonnegative")
    return result


def micros(value: str | int | float) -> int:
    return int((amount(value) * 1000000).to_integral_value(rounding=ROUND_CEILING))


@dataclass(frozen=True)
class Price:
    input_per_million: str
    output_per_million: str

    def __post_init__(self):
        amount(self.input_per_million)
        amount(self.output_per_million)

    def cost(self, input_tokens: int, output_tokens: int) -> int:
        if type(input_tokens) is not int or type(output_tokens) is not int or min(input_tokens, output_tokens) < 0:
            raise ValueError("Invalid token usage")
        return int((amount(self.input_per_million) * input_tokens + amount(self.output_per_million) * output_tokens)
                   .to_integral_value(rounding=ROUND_CEILING))


def load_prices(path: Path) -> dict[str, Price]:
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    if data.get("schema_version") != 1:
        raise ValueError("Invalid price schema")
    return {name: Price(**rates) for name, rates in data["prices"].items()}


class BudgetAccount:
    """Atomic local reservations. This is conservative accounting, not provider billing."""
    def __init__(self, state_dir: Path, account_id: str, limit_usd: str, prices: dict[str, Price]):
        state_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(state_dir / "maintenance.sqlite", timeout=30)
        self.account_id = account_id
        try:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS budgets(account_id TEXT PRIMARY KEY, limit_micros INTEGER, policy TEXT);
                CREATE TABLE IF NOT EXISTS reservations(reservation_id TEXT PRIMARY KEY, account_id TEXT,
                    reserved INTEGER NOT NULL, accounted INTEGER, state TEXT NOT NULL);
            """)
            policy = canonical({key: asdict(value) for key, value in prices.items()})
            limit = micros(limit_usd)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO budgets VALUES(?,?,?)", (account_id, limit, policy))
            previous = self.db.execute("SELECT limit_micros,policy FROM budgets WHERE account_id=?", (account_id,)).fetchone()
            if previous != (limit, policy):
                raise ValueError("Budget/price policy changed; use a new run ID")
        except BaseException:
            self.db.close()
            raise

    def __enter__(self) -> BudgetAccount:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self):
        self.db.close()

    def reserve(self, reservation_id: str, cost_micros: int) -> bool:
        if type(cost_micros) is not int or cost_micros < 0:
            raise ValueError("Invalid reservation")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.db.execute("SELECT 1 FROM reservations WHERE reservation_id=?", (reservation_id,)).fetchone():
                raise ValueError("Reservation already exists")
            spent = self.db.execute("SELECT COALESCE(sum(COALESCE(accounted,reserved)),0) FROM reservations WHERE account_id=?",
                                    (self.account_id,)).fetchone()[0]
            limit = self.db.execute("SELECT limit_micros FROM budgets WHERE account_id=?", (self.account_id,)).fetchone()[0]
            if spent + cost_micros > limit:
                self.db.rollback()
                return False
            self.db.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                            (reservation_id, self.account_id, cost_micros, None, "reserved"))
            self.db.commit()
            return True
        except BaseException:
            self.db.rollback()
            raise

    def settle(self, reservation_id: str, accounted_micros: int | None = None) -> None:
        if accounted_micros is not None and (type(accounted_micros) is not int or accounted_micros < 0):
            raise ValueError("Invalid accounted amount")
        with self.db:
            cursor = self.db.execute("UPDATE reservations SET accounted=COALESCE(?,reserved),state='settled' "
                                     "WHERE reservation_id=? AND account_id=? AND state='reserved'",
                                     (accounted_micros, reservation_id, self.account_id))
            if cursor.rowcount != 1:
                raise ValueError("Unknown or settled reservation")

    def summary(self) -> dict:
        limit = self.db.execute("SELECT limit_micros FROM budgets WHERE account_id=?", (self.account_id,)).fetchone()[0]
        total = self.db.execute("SELECT COALESCE(sum(COALESCE(accounted,reserved)),0) FROM reservations WHERE account_id=?",
                                (self.account_id,)).fetchone()[0]
        return {"limit_usd": str(Decimal(limit) / 1000000), "accounted_usd": str(Decimal(total) / 1000000),
                "remaining_usd": str(Decimal(max(0, limit-total)) / 1000000), "overrun": total > limit,
                "billing_verified": False, "unknown_costs_retain_reservations": True}


class SharedRateLimiter:
    """SQLite coordinates process-local clients sharing one state directory."""
    def __init__(self, state_dir: Path):
        self.path = state_dir / "pacing.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS pacing(bucket TEXT PRIMARY KEY, next_at REAL NOT NULL)")

    def wait(self, bucket: str, rpm: int) -> None:
        if rpm <= 0:
            return
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT next_at FROM pacing WHERE bucket=?", (bucket,)).fetchone()
                scheduled = max(time.time(), row[0] if row else 0)
                db.execute("INSERT INTO pacing VALUES(?,?) ON CONFLICT(bucket) DO UPDATE SET next_at=excluded.next_at",
                           (bucket, scheduled + 60 / rpm))
        delay = scheduled - time.time()
        if delay > 0:
            time.sleep(delay)


def plan_calls(tasks: list, models: list, spec, prices: dict[str, Price], attempts: int = 1) -> dict:
    rows, total = [], 0
    for model in models:
        if not model.is_mock and model.config_id not in prices:
            raise ValueError("Missing price for selected model")
        for task in tasks:
            cost = 0 if model.is_mock else prices[model.config_id].cost(len(spec.render(task.model_input()).encode()) + 512, spec.max_output_tokens) * 3
            total += cost * attempts
            rows.append({"model_id": model.config_id, "task_id": task.problem_id, "reservation_micros_per_generation": cost})
    return {"estimated_reservation_usd": str(Decimal(total) / 1000000), "generation_calls": len(rows)*attempts,
            "maximum_http_requests": sum(0 if model.is_mock else len(tasks)*attempts*3 for model in models),
            "policy": "utf8-bytes-plus-512-input-tokens; three HTTP requests reserved; provider billing may differ", "calls": rows}
