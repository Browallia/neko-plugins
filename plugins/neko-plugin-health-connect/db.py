"""Cross-platform standalone SQLite store for Android Health Connect & Xiaomi Health."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_metrics (
    day TEXT PRIMARY KEY,
    steps INTEGER,
    active_energy_kcal REAL,
    resting_heart_rate REAL,
    avg_heart_rate REAL,
    hrv_ms REAL,
    spo2_pct REAL,
    weight_kg REAL,
    source TEXT NOT NULL DEFAULT 'neko_simple_v1',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sleep_sessions (
    sleep_day TEXT PRIMARY KEY,
    total_sleep_hours REAL,
    deep_hours REAL,
    core_hours REAL,
    rem_hours REAL,
    awake_hours REAL,
    efficiency_pct REAL,
    bedtime_at TEXT,
    wakeup_at TEXT,
    source TEXT NOT NULL DEFAULT 'neko_simple_v1',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workouts (
    dedup_key TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    workout_type TEXT NOT NULL,
    start_at TEXT NOT NULL,
    duration_min REAL NOT NULL,
    distance_km REAL,
    energy_kcal REAL,
    avg_hr REAL,
    source TEXT NOT NULL DEFAULT 'neko_simple_v1',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hc_workouts_day ON workouts(day DESC);

CREATE TABLE IF NOT EXISTS ingest_log (
    payload_sha256 TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    imported_days INTEGER NOT NULL DEFAULT 0,
    imported_sleep INTEGER NOT NULL DEFAULT 0,
    imported_workouts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class HealthStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def initialize(self) -> None:
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError("健康数据库路径禁止使用符号链接")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(self.path, flags, 0o600)
        os.close(fd)
        with self.connect() as db:
            db.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def has_ingested(self, digest: str) -> bool:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT 1 FROM ingest_log WHERE payload_sha256=?", (digest,)
            ).fetchone()
            return row is not None

    def upsert_bundle(
        self,
        *,
        daily: dict[str, dict[str, Any]],
        sleep: dict[str, dict[str, Any]],
        workouts: list[dict[str, Any]],
        source: str,
        payload_sha256: str = "",
    ) -> dict[str, int]:
        stamp = _now_iso()
        with closing(self.connect()) as db, db:
            if payload_sha256:
                exists = db.execute(
                    "SELECT 1 FROM ingest_log WHERE payload_sha256=?", (payload_sha256,)
                ).fetchone()
                if exists:
                    return {"duplicate": 1, "days": 0, "sleep": 0, "workouts": 0}

            for day, row in daily.items():
                db.execute(
                    """INSERT INTO daily_metrics(
                           day, steps, active_energy_kcal, resting_heart_rate,
                           avg_heart_rate, hrv_ms, spo2_pct, weight_kg, source, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(day) DO UPDATE SET
                           steps = COALESCE(excluded.steps, daily_metrics.steps),
                           active_energy_kcal = COALESCE(excluded.active_energy_kcal, daily_metrics.active_energy_kcal),
                           resting_heart_rate = COALESCE(excluded.resting_heart_rate, daily_metrics.resting_heart_rate),
                           avg_heart_rate = COALESCE(excluded.avg_heart_rate, daily_metrics.avg_heart_rate),
                           hrv_ms = COALESCE(excluded.hrv_ms, daily_metrics.hrv_ms),
                           spo2_pct = COALESCE(excluded.spo2_pct, daily_metrics.spo2_pct),
                           weight_kg = COALESCE(excluded.weight_kg, daily_metrics.weight_kg),
                           source = excluded.source,
                           updated_at = excluded.updated_at""",
                    (
                        day,
                        row.get("steps"),
                        row.get("active_energy_kcal"),
                        row.get("resting_heart_rate"),
                        row.get("avg_heart_rate"),
                        row.get("hrv_ms"),
                        row.get("spo2_pct"),
                        row.get("weight_kg"),
                        source,
                        stamp,
                    ),
                )

            for sday, srow in sleep.items():
                db.execute(
                    """INSERT INTO sleep_sessions(
                           sleep_day, total_sleep_hours, deep_hours, core_hours,
                           rem_hours, awake_hours, efficiency_pct, bedtime_at, wakeup_at,
                           source, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(sleep_day) DO UPDATE SET
                           total_sleep_hours = COALESCE(excluded.total_sleep_hours, sleep_sessions.total_sleep_hours),
                           deep_hours = COALESCE(excluded.deep_hours, sleep_sessions.deep_hours),
                           core_hours = COALESCE(excluded.core_hours, sleep_sessions.core_hours),
                           rem_hours = COALESCE(excluded.rem_hours, sleep_sessions.rem_hours),
                           awake_hours = COALESCE(excluded.awake_hours, sleep_sessions.awake_hours),
                           efficiency_pct = COALESCE(excluded.efficiency_pct, sleep_sessions.efficiency_pct),
                           bedtime_at = COALESCE(excluded.bedtime_at, sleep_sessions.bedtime_at),
                           wakeup_at = COALESCE(excluded.wakeup_at, sleep_sessions.wakeup_at),
                           source = excluded.source,
                           updated_at = excluded.updated_at""",
                    (
                        sday,
                        srow.get("total_sleep_hours"),
                        srow.get("deep_hours"),
                        srow.get("core_hours"),
                        srow.get("rem_hours"),
                        srow.get("awake_hours"),
                        srow.get("efficiency_pct"),
                        srow.get("bedtime_at"),
                        srow.get("wakeup_at"),
                        source,
                        stamp,
                    ),
                )

            w_count = 0
            for w in workouts:
                db.execute(
                    """INSERT INTO workouts(
                           dedup_key, day, workout_type, start_at, duration_min,
                           distance_km, energy_kcal, avg_hr, source, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(dedup_key) DO UPDATE SET
                           duration_min = excluded.duration_min,
                           distance_km = COALESCE(excluded.distance_km, workouts.distance_km),
                           energy_kcal = COALESCE(excluded.energy_kcal, workouts.energy_kcal),
                           avg_hr = COALESCE(excluded.avg_hr, workouts.avg_hr),
                           source = excluded.source,
                           updated_at = excluded.updated_at""",
                    (
                        w["dedup_key"],
                        w["day"],
                        w["workout_type"],
                        w["start_at"],
                        w["duration_min"],
                        w.get("distance_km"),
                        w.get("energy_kcal"),
                        w.get("avg_hr"),
                        source,
                        stamp,
                    ),
                )
                w_count += 1

            if payload_sha256:
                db.execute(
                    """INSERT OR IGNORE INTO ingest_log(
                           payload_sha256, source, imported_days, imported_sleep,
                           imported_workouts, created_at
                       ) VALUES (?, ?, ?, ?, ?, ?)""",
                    (payload_sha256, source, len(daily), len(sleep), w_count, stamp),
                )
        return {"duplicate": 0, "days": len(daily), "sleep": len(sleep), "workouts": w_count}

    def stats(self) -> dict[str, Any]:
        with closing(self.connect()) as db:
            days = db.execute("SELECT COUNT(*), MIN(day), MAX(day) FROM daily_metrics").fetchone()
            sleeps = db.execute("SELECT COUNT(*) FROM sleep_sessions").fetchone()[0]
            workouts = db.execute("SELECT COUNT(*) FROM workouts").fetchone()[0]
            ingests = db.execute("SELECT COUNT(*), MAX(created_at) FROM ingest_log").fetchone()
        return {
            "days": int(days[0] or 0),
            "min_day": days[1] or "",
            "max_day": days[2] or "",
            "sleep_nights": int(sleeps or 0),
            "workouts": int(workouts or 0),
            "ingest_runs": int(ingests[0] or 0),
            "last_ingest_at": ingests[1] or "",
        }
