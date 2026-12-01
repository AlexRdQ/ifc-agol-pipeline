"""SQLite state: one row per IFC (hash, cache GDB, status) and per group (version, SLPK, AGOL item)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ifc_state (
    name TEXT PRIMARY KEY, group_id TEXT NOT NULL, file_hash TEXT NOT NULL, last_processed REAL NOT NULL,
    gdb_path TEXT, status TEXT NOT NULL, error_message TEXT);
CREATE TABLE IF NOT EXISTS group_state (
    group_id TEXT PRIMARY KEY, version_hash TEXT NOT NULL, slpk_path TEXT, last_built REAL NOT NULL,
    last_published REAL, scene_layer_item_id TEXT, staging_item_id TEXT, last_publish_token TEXT,
    publish_retry INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS publication_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, slpk_path TEXT NOT NULL,
    published_at REAL NOT NULL, credits_used REAL, metadata TEXT);
"""
# Columns added after the first release; created on old databases.
_GROUP_COLUMNS = {"scene_layer_item_id": "TEXT", "staging_item_id": "TEXT", "last_publish_token": "TEXT",
                  "publish_retry": "INTEGER DEFAULT 0"}


@dataclass
class IFCState:
    name: str
    group_id: str
    file_hash: str
    last_processed: float
    gdb_path: Optional[str]
    status: str
    error_message: Optional[str]


@dataclass
class GroupState:
    group_id: str
    version_hash: str
    slpk_path: Optional[str]
    last_built: float
    last_published: Optional[float]
    scene_layer_item_id: Optional[str]
    publish_retry: int = 0

    @property
    def needs_publish(self) -> bool:
        """Built after its last publication, or a previous publication failed.

        Releases before 4.0 also bumped ``last_built`` a few ms *after* recording a
        publication, hence the one-minute tolerance.
        """
        return bool(self.slpk_path) and (bool(self.publish_retry) or not self.last_published
                                         or self.last_published + 60 < self.last_built)


def _row(cls, row: sqlite3.Row):
    keys = row.keys()
    return cls(**{f.name: row[f.name] for f in fields(cls) if f.name in keys})


class IFCStateStore:
    """Thread-safe (one connection per call, writes serialised)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            existing = {r["name"] for r in conn.execute("PRAGMA table_info(group_state)")}
            for column, kind in _GROUP_COLUMNS.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE group_state ADD COLUMN {column} {kind}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _write(self, sql: str, params: tuple = ()) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(sql, params)

    # ----- IFCs -----
    def get_ifc(self, name: str) -> Optional[IFCState]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM ifc_state WHERE name = ?", (name,)).fetchone()
        return _row(IFCState, row) if row else None

    def iter_ifcs(self, group_id: Optional[str] = None) -> Iterator[IFCState]:
        sql, params = ("SELECT * FROM ifc_state WHERE group_id = ?", (group_id,)) if group_id else ("SELECT * FROM ifc_state", ())
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return (_row(IFCState, r) for r in rows)

    def upsert_ifc(self, *, name: str, group_id: str, file_hash: str, gdb_path: Optional[str], status: str,
                   error_message: Optional[str] = None) -> None:
        self._write(
            """INSERT INTO ifc_state (name, group_id, file_hash, last_processed, gdb_path, status, error_message)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET group_id = excluded.group_id, file_hash = excluded.file_hash,
                 last_processed = excluded.last_processed, gdb_path = excluded.gdb_path, status = excluded.status,
                 error_message = excluded.error_message""",
            (name, group_id, file_hash, time.time(), gdb_path, status, error_message))

    def mark_ifc_failed(self, *, name: str, group_id: str, file_hash: str, error_message: str) -> None:
        """Record a failure but keep the last good cache (and its hash) so the layer keeps the old version."""
        self._write(
            """INSERT INTO ifc_state (name, group_id, file_hash, last_processed, gdb_path, status, error_message)
               VALUES (?, ?, ?, ?, NULL, 'error', ?)
               ON CONFLICT(name) DO UPDATE SET status = 'error', error_message = excluded.error_message,
                 last_processed = excluded.last_processed""",
            (name, group_id, file_hash, time.time(), error_message))

    def delete_ifc(self, name: str) -> None:
        self._write("DELETE FROM ifc_state WHERE name = ?", (name,))

    # ----- groups -----
    def get_group(self, group_id: str) -> Optional[GroupState]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM group_state WHERE group_id = ?", (group_id,)).fetchone()
        return _row(GroupState, row) if row else None

    def iter_groups(self) -> Iterator[GroupState]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM group_state").fetchall()
        return (_row(GroupState, r) for r in rows)

    def record_build(self, group_id: str, version_hash: str, slpk_path: Optional[str]) -> None:
        self._write(
            """INSERT INTO group_state (group_id, version_hash, slpk_path, last_built) VALUES (?, ?, ?, ?)
               ON CONFLICT(group_id) DO UPDATE SET version_hash = excluded.version_hash,
                 slpk_path = excluded.slpk_path, last_built = excluded.last_built""",
            (group_id, version_hash, slpk_path, time.time()))

    def update_group(self, group_id: str, **values: Any) -> None:
        """Set publication columns (scene_layer_item_id, last_published, publish_retry, last_publish_token)."""
        allowed = {"scene_layer_item_id", "last_published", "publish_retry", "last_publish_token", "slpk_path"}
        if set(values) - allowed:
            raise ValueError(f"unknown group_state column(s): {set(values) - allowed}")
        if values:
            assignments = ", ".join(f"{k} = ?" for k in values)
            self._write(f"UPDATE group_state SET {assignments} WHERE group_id = ?", (*values.values(), group_id))

    def log_publication(self, group_id: str, slpk_path: str, metadata: Dict[str, Any]) -> None:
        self._write("INSERT INTO publication_log (group_id, slpk_path, published_at, metadata) VALUES (?, ?, ?, ?)",
                    (group_id, slpk_path, time.time(), json.dumps(metadata, default=str)))

    def latest_publications(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT group_id, slpk_path, published_at, metadata FROM publication_log ORDER BY published_at DESC LIMIT ?",
                (limit,))]
