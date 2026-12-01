"""Stage metrics of every run: SQLite file by default, Postgres when a DSN is configured.

Telemetry must never break a run: every failure is logged and swallowed.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from utils.logger import get_logger

logger = get_logger("utils.telemetry")

_PG_SCHEMA = """
CREATE SCHEMA IF NOT EXISTS gis_telemetry;
CREATE TABLE IF NOT EXISTS gis_telemetry.run (run_id TEXT PRIMARY KEY, started_at TIMESTAMP NOT NULL,
    ended_at TIMESTAMP, pipeline_name TEXT, args_json JSONB, status TEXT, notes JSONB);
CREATE TABLE IF NOT EXISTS gis_telemetry.event (event_id BIGSERIAL PRIMARY KEY,
    run_id TEXT REFERENCES gis_telemetry.run(run_id) ON DELETE CASCADE, at TIMESTAMP NOT NULL,
    level TEXT, message TEXT, details JSONB, version_urn TEXT, item_urn TEXT);
"""


@dataclass
class StageMetric:
    run_id: str
    stage: str
    duration_seconds: float
    payload: Dict[str, Any]


class TelemetryRecorder:
    def __init__(self, metrics_store: Optional[Path], postgres_dsn: Optional[str] = None) -> None:
        self.metrics_store = Path(metrics_store) if metrics_store else None
        self.dsn = postgres_dsn
        try:
            if self.dsn:
                self._pg(_PG_SCHEMA)
            elif self.metrics_store:
                self.metrics_store.parent.mkdir(parents=True, exist_ok=True)
                self._sqlite("CREATE TABLE IF NOT EXISTS run_metrics (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,"
                             " stage TEXT NOT NULL, duration_seconds REAL NOT NULL, payload TEXT, created_at REAL NOT NULL)")
        except Exception as exc:
            logger.error("Telemetry disabled: %s", exc)
            self.dsn = self.metrics_store = None

    def _sqlite(self, sql: str, params: tuple = ()) -> List[tuple]:
        with sqlite3.connect(self.metrics_store) as conn:
            return conn.execute(sql, params).fetchall()

    def _pg(self, sql: str, params: tuple = ()) -> List[tuple]:
        import psycopg2

        conn = psycopg2.connect(self.dsn)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall() if cur.description else []
        finally:
            conn.close()

    def _safe(self, fn, *args) -> List[tuple]:
        try:
            return fn(*args)
        except Exception as exc:
            logger.error("Telemetry write failed: %s", exc)
            return []

    def begin_run(self, run_id: str, run_type: str, args: Dict[str, Any], started_at: datetime) -> None:
        if self.dsn:
            self._safe(self._pg, "INSERT INTO gis_telemetry.run (run_id, started_at, pipeline_name, args_json, status)"
                       " VALUES (%s, %s, %s, %s, 'running') ON CONFLICT (run_id) DO NOTHING",
                       (run_id, started_at, run_type, json.dumps(args)))

    def finish_run(self, run_id: str, notes: Dict[str, Any], status: str) -> None:
        if self.dsn:
            self._safe(self._pg, "UPDATE gis_telemetry.run SET ended_at = %s, status = %s, notes = %s WHERE run_id = %s",
                       (datetime.now(timezone.utc).replace(tzinfo=None), status, json.dumps(notes, default=str), run_id))

    def record(self, run_id: str, stage: str, duration: float, payload: Optional[Dict[str, Any]] = None) -> None:
        payload = payload or {}
        if self.dsn:
            self._safe(self._pg, "INSERT INTO gis_telemetry.event (run_id, at, level, message, details) VALUES (%s, %s, 'stage', %s, %s)",
                       (run_id, datetime.now(timezone.utc).replace(tzinfo=None), stage,
                        json.dumps({"duration_seconds": duration, "payload": payload}, default=str)))
        elif self.metrics_store:
            self._safe(self._sqlite, "INSERT INTO run_metrics (run_id, stage, duration_seconds, payload, created_at) VALUES (?, ?, ?, ?, ?)",
                       (run_id, stage, duration, json.dumps(payload, default=str), time.time()))

    def dump_run(self, run_id: str) -> List[StageMetric]:
        if self.dsn:
            rows = self._safe(self._pg, "SELECT message, details FROM gis_telemetry.event WHERE run_id = %s ORDER BY event_id", (run_id,))
            out = []
            for stage, details in rows:
                details = details if isinstance(details, dict) else json.loads(details or "{}")
                out.append(StageMetric(run_id, stage, float(details.get("duration_seconds", 0)), details.get("payload") or {}))
            return out
        if not self.metrics_store:
            return []
        rows = self._safe(self._sqlite, "SELECT stage, duration_seconds, payload FROM run_metrics WHERE run_id = ? ORDER BY id", (run_id,))
        return [StageMetric(run_id, stage, secs, json.loads(payload or "{}")) for stage, secs, payload in rows]
