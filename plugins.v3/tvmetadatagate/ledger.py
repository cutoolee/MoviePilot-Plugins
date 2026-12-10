"""Persistent work items for delayed import and metadata refresh."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkItem:
    key: str
    state: str
    reason: str
    data: dict
    first_seen: float
    updated_at: float
    notified: bool


class WorkLedger:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS work (
                    key TEXT PRIMARY KEY, state TEXT NOT NULL, reason TEXT NOT NULL,
                    payload TEXT NOT NULL, first_seen REAL NOT NULL, updated_at REAL NOT NULL,
                    notified INTEGER NOT NULL DEFAULT 0
                )
            """)
            yield db

    @staticmethod
    def _item(row: tuple) -> WorkItem:
        key, state, reason, payload, first_seen, updated_at, notified = row
        return WorkItem(key, state, reason, json.loads(payload), first_seen, updated_at, bool(notified))

    def get(self, key: str) -> WorkItem | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM work WHERE key = ?", (key,)).fetchone()
        return self._item(row) if row else None

    def put(self, key: str, state: str, reason: str, data: dict) -> None:
        now = time.time()
        with self._connect() as db:
            db.execute("""
                INSERT INTO work (key, state, reason, payload, first_seen, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET state = excluded.state, reason = excluded.reason,
                    payload = excluded.payload, updated_at = excluded.updated_at
            """, (key, state, reason, json.dumps(data, ensure_ascii=False), now, now))

    def list_recent(self, *, active_only: bool = False, limit: int = 100) -> list[WorkItem]:
        with self._connect() as db:
            if active_only:
                rows = db.execute("""
                    SELECT * FROM work WHERE state IN ('transfer_pending', 'inspect_pending', 'refresh_pending')
                    ORDER BY updated_at, key LIMIT ?
                """, (limit,)).fetchall()
            else:
                rows = db.execute("""
                    SELECT * FROM work WHERE state NOT IN ('complete', 'superseded', 'filtered')
                    ORDER BY CASE WHEN state IN ('updated', 'imported', 'expired') THEN 1 ELSE 0 END,
                        updated_at DESC, key LIMIT ?
                """, (limit,)).fetchall()
        return [self._item(row) for row in rows]

    def mark_notified(self, key: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE work SET notified = 1 WHERE key = ?", (key,))

    def cursor(self, initial: tuple[str, int]) -> tuple[str, int]:
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS intake_cursor (
                    stream TEXT PRIMARY KEY, history_date TEXT NOT NULL, history_id INTEGER NOT NULL
                )
            """)
            db.execute("INSERT OR IGNORE INTO intake_cursor VALUES ('tv_success', ?, ?)", initial)
            return db.execute("""
                SELECT history_date, history_id FROM intake_cursor WHERE stream = 'tv_success'
            """).fetchone()

    def advance_cursor(self, cursor: tuple[str, int]) -> None:
        date, row_id = cursor
        with self._connect() as db:
            db.execute("""
                UPDATE intake_cursor SET history_date = ?, history_id = ?
                WHERE stream = 'tv_success' AND (
                    history_date < ? OR (history_date = ? AND history_id < ?)
                )
            """, (date, row_id, date, date, row_id))
