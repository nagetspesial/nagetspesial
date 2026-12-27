"""SQLite state, so a restart never forgets or repeats a trade."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trades (
    account TEXT NOT NULL, key TEXT NOT NULL,
    symbol TEXT NOT NULL, side TEXT NOT NULL,
    entry_low REAL NOT NULL, entry_high REAL NOT NULL, sl REAL NOT NULL, tp REAL NOT NULL,
    status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, expires REAL NOT NULL,
    ticket INTEGER, lots REAL, fill REAL, opened REAL, closed REAL,
    risk_money REAL, be_done INTEGER NOT NULL DEFAULT 0, pnl REAL,
    PRIMARY KEY (account, key)
);
"""


class Store:
    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;" + SCHEMA)

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return default if row is None else json.loads(row["v"])

    def set(self, key: str, value: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value)))

    def add(self, **fields: Any) -> bool:
        """False if this signal was already recorded for this account."""
        columns = ",".join(fields)
        marks = ",".join("?" * len(fields))
        cursor = self.db.execute(
            f"INSERT OR IGNORE INTO trades ({columns}) VALUES ({marks})", tuple(fields.values())
        )
        return cursor.rowcount == 1

    def update(self, account: str, key: str, **fields: Any) -> None:
        sets = ",".join(f"{name}=?" for name in fields)
        self.db.execute(
            f"UPDATE trades SET {sets} WHERE account=? AND key=?", (*fields.values(), account, key)
        )

    def trade(self, account: str, key: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM trades WHERE account=? AND key=?", (account, key)
        ).fetchone()

    def trades(self, account: str, *statuses: str) -> list[sqlite3.Row]:
        marks = ",".join("?" * len(statuses))
        return self.db.execute(
            f"SELECT * FROM trades WHERE account=? AND status IN ({marks}) ORDER BY created",
            (account, *statuses),
        ).fetchall()

    def opened_since(self, account: str, since: float) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM trades WHERE account=? AND opened>=?", (account, since)
        ).fetchone()[0]
