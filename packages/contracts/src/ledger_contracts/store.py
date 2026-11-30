import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import HTTPException

from .models import Directory, Event


DIRECTORY_SQL = """
CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id),
    currency TEXT NOT NULL
);
"""

EVENTS_SQL = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    account_id TEXT,
    entity_id TEXT,
    kind TEXT NOT NULL,
    effective INTEGER NOT NULL,
    recorded INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_account ON events (account_id, kind, effective);
"""

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def micros(value: datetime) -> int:
    return (value - _EPOCH) // timedelta(microseconds=1)


def encode(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class Store:
    def __init__(self, path: Path, schema: str):
        self.path = path
        with self.transaction() as db:
            db.executescript(schema)

    @contextmanager
    def transaction(self, *, write: bool = False):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db
        finally:
            db.close()


def seed_directory(db, directory: Directory):
    for account in directory.accounts:
        db.execute("INSERT OR IGNORE INTO accounts VALUES (?, ?)", (account.id, account.name))
        if db.execute("SELECT name FROM accounts WHERE id = ?", (account.id,)).fetchone()[0] != account.name:
            raise HTTPException(409, "Account seed differs from existing state")
    for entity in directory.entities:
        db.execute("INSERT OR IGNORE INTO entities VALUES (?, ?, ?)", (entity.id, entity.account_id, entity.currency))
        row = db.execute("SELECT account_id, currency FROM entities WHERE id = ?", (entity.id,)).fetchone()
        if tuple(row) != (entity.account_id, entity.currency):
            raise HTTPException(409, "Entity seed differs from existing state")


def append_event(db, event: Event, account_id: str | None) -> int:
    payload = encode(event.model_dump(mode="json", exclude_none=True))
    existing = db.execute("SELECT seq, account_id, body FROM events WHERE id = ?", (event.id,)).fetchone()
    if existing:
        if existing["body"] != payload or existing["account_id"] != account_id:
            raise HTTPException(409, "Event ID is already bound to a different record")
        return existing["seq"]
    inserted = db.execute(
        """INSERT INTO events (id, account_id, entity_id, kind, effective, recorded, body)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (event.id, account_id, event.entity_id, event.kind,
         micros(event.effective_at), micros(event.recorded_at), payload),
    )
    return inserted.lastrowid
