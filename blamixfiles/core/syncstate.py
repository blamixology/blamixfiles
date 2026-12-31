"""What a two-way sync profile looked like after its last run: one small SQLite file per profile.

It is what tells "deleted there" from "new here". An item is stored only when both sides
were in step, so anything missing or unreadable here just means "no history": the sync then
copies, and never deletes, on the strength of it."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from ..paths import data_dir


def state_dir() -> Path:
    return data_dir() / "sync-state"


def path_for(profile: str) -> Path:
    return state_dir() / (hashlib.sha256(profile.lower().encode()).hexdigest()[:24] + ".db")


def state_key(site_id: str, local_root: str, remote_root: str) -> str:
    return json.dumps([site_id, os.path.normcase(os.path.abspath(local_root)), remote_root.rstrip("/") or "/"])


class State:
    """The history of one profile. `items` is rel -> record, or None when there is none yet (or it
    belongs to other folders: the profile was saved again with a different site or path)."""

    def __init__(self, profile: str, site_id: str, local_root: str, remote_root: str):
        self.path = path_for(profile)
        self.key = state_key(site_id, local_root, remote_root)
        self.items: dict[str, dict] | None = self._load()

    def _load(self) -> dict[str, dict] | None:
        if not self.path.is_file():
            return None
        try:
            with closing(sqlite3.connect(self.path)) as db:
                row = db.execute("SELECT value FROM meta WHERE name = 'key'").fetchone()
                if row is None or row[0] != self.key:
                    return None
                return {rel: json.loads(data) for rel, data in db.execute("SELECT rel, data FROM items")}
        except (sqlite3.Error, ValueError, OSError):
            return None

    def save(self, items: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._write(items)
        except sqlite3.DatabaseError:       # a damaged file: start a new one
            self.path.unlink(missing_ok=True)
            self._write(items)
        self.items = dict(items)

    def _write(self, items: dict[str, dict]) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:   # one transaction: all or nothing
            db.execute("CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS items (rel TEXT PRIMARY KEY, data TEXT)")
            db.execute("DELETE FROM items")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('key', ?)", (self.key,))
            db.executemany("INSERT INTO items VALUES (?, ?)",
                           [(rel, json.dumps(data)) for rel, data in items.items()])


def forget(profile: str) -> None:
    try:
        path_for(profile).unlink(missing_ok=True)
    except OSError:
        pass
