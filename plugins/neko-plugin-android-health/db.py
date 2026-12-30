"""Cross-platform standalone SQLite store for Android Health Sync."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from typing import Any

from .adapters import InputError, PointVersion, parse_payload, point_version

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

CREATE TABLE IF NOT EXISTS point_metric_versions (
    day TEXT NOT NULL,
    metric TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    record_updated_at TEXT,
    PRIMARY KEY (day, metric)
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

CREATE TABLE IF NOT EXISTS sleep_segments (
    segment_key TEXT PRIMARY KEY,
    sleep_day TEXT NOT NULL,
    total_sleep_hours REAL NOT NULL,
    deep_hours REAL,
    core_hours REAL,
    rem_hours REAL,
    awake_hours REAL,
    efficiency_pct REAL,
    bedtime_at TEXT,
    wakeup_at TEXT,
    source TEXT NOT NULL,
    record_updated_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hc_segments_day ON sleep_segments(sleep_day);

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
    record_updated_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hc_workouts_day ON workouts(day DESC);

CREATE TABLE IF NOT EXISTS hc_interval_records (
    dedup_key TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    record_updated_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hc_intervals_day_metric ON hc_interval_records(day, metric);

CREATE TABLE IF NOT EXISTS webdav_seen (
    url TEXT PRIMARY KEY,
    etag TEXT NOT NULL DEFAULT '',
    last_modified TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    fail_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0,
    last_checked_at REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""

INGEST_LOG = """
CREATE TABLE IF NOT EXISTS ingest_log (
    ingest_id INTEGER PRIMARY KEY,
    payload_sha256 TEXT NOT NULL,
    source TEXT NOT NULL,
    source_key TEXT NOT NULL DEFAULT '',
    imported_days INTEGER NOT NULL DEFAULT 0,
    imported_sleep INTEGER NOT NULL DEFAULT 0,
    imported_workouts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""

UPGRADE_COLUMNS = {
    "workouts": {"record_updated_at": "TEXT"},
    "hc_interval_records": {"record_updated_at": "TEXT"},
    "webdav_seen": {
        "last_modified": "TEXT NOT NULL DEFAULT ''",
        "status": "TEXT NOT NULL DEFAULT 'ok'",
        "fail_count": "INTEGER NOT NULL DEFAULT 0",
        "next_retry_at": "REAL NOT NULL DEFAULT 0",
        "last_checked_at": "REAL NOT NULL DEFAULT 0",
    },
}


@dataclass(frozen=True)
class SyncRun:
    generation: int
    cancel_event: Event = field(default_factory=Event)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _initialize_log(db: sqlite3.Connection) -> None:
    # The old digest primary key prevented logging a return to an earlier snapshot.
    legacy = any(
        row["name"] == "payload_sha256" and row["pk"]
        for row in db.execute("PRAGMA table_info(ingest_log)")
    )
    if legacy:
        db.execute("ALTER TABLE ingest_log RENAME TO ingest_log_legacy")
    db.execute(INGEST_LOG)
    if legacy:
        db.execute(
            """INSERT INTO ingest_log(
                   payload_sha256, source, imported_days, imported_sleep, imported_workouts, created_at
               )
               SELECT payload_sha256, source, imported_days, imported_sleep, imported_workouts, created_at
               FROM ingest_log_legacy ORDER BY rowid"""
        )
        db.execute("DROP TABLE ingest_log_legacy")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingest_latest ON ingest_log(source, source_key, ingest_id DESC)"
    )


def _is_latest(db: sqlite3.Connection, source: str, source_key: str, digest: str) -> bool:
    row = db.execute(
        """SELECT payload_sha256 FROM ingest_log WHERE source=? AND source_key=?
           ORDER BY ingest_id DESC LIMIT 1""",
        (source, source_key),
    ).fetchone()
    return row is not None and row[0] == digest


def _mark_webdav_seen(
    db: sqlite3.Connection, url: str, etag: str, last_modified: str, fail_count: int = 0
) -> None:
    now = time.time()
    delay = min(3600, 60 * 2 ** min(fail_count - 1, 6)) if fail_count else 0
    db.execute(
        """INSERT INTO webdav_seen(
               url, etag, last_modified, status, fail_count, next_retry_at, last_checked_at, updated_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(url) DO UPDATE SET
               etag=excluded.etag, last_modified=excluded.last_modified, status=excluded.status,
               fail_count=excluded.fail_count, next_retry_at=excluded.next_retry_at,
               last_checked_at=excluded.last_checked_at, updated_at=excluded.updated_at""",
        (
            url, etag, last_modified, "failed" if fail_count else "ok", fail_count,
            now + delay if fail_count else 0, now, _now_iso(),
        ),
    )


def _rebuild_sleep(db: sqlite3.Connection, day: str, stamp: str) -> None:
    rows = db.execute(
        """SELECT * FROM sleep_segments WHERE sleep_day=?
           ORDER BY total_sleep_hours DESC, segment_key""",
        (day,),
    ).fetchall()
    if not rows:
        db.execute("DELETE FROM sleep_sessions WHERE sleep_day=?", (day,))
        return
    primary = rows[0]

    def subtotal(column: str) -> float | None:
        values = [row[column] for row in rows if row[column] is not None]
        return round(min(24.0, sum(values)), 2) if values else None

    total = subtotal("total_sleep_hours")
    awake = subtotal("awake_hours")
    efficiency = primary["efficiency_pct"]
    if awake is not None and total and (len(rows) > 1 or efficiency is None):
        efficiency = round(100 * total / (total + awake), 1)
    db.execute(
        """INSERT OR REPLACE INTO sleep_sessions(
               sleep_day, total_sleep_hours, deep_hours, core_hours, rem_hours,
               awake_hours, efficiency_pct, bedtime_at, wakeup_at, source, updated_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            day, total, subtotal("deep_hours"), subtotal("core_hours"), subtotal("rem_hours"),
            awake, efficiency, primary["bedtime_at"], primary["wakeup_at"], primary["source"], stamp,
        ),
    )


class HealthStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._sync_generation = 0
        self._sync_gate = Lock()

    def begin_sync(self) -> SyncRun:
        with self._sync_gate:
            self._sync_generation += 1
            return SyncRun(self._sync_generation)

    def cancel_sync(self, run: SyncRun) -> None:
        with self._sync_gate:
            run.cancel_event.set()

    def _check_sync(self, run: SyncRun | None) -> None:
        if run and (run.cancel_event.is_set() or run.generation != self._sync_generation):
            raise asyncio.CancelledError

    @contextmanager
    def _write(self, run: SyncRun | None):
        self._check_sync(run)
        with closing(self.connect()) as db, db:
            self._check_sync(run)
            db.execute("BEGIN IMMEDIATE")
            self._check_sync(run)
            yield db
            if run:
                # Linearize cancellation and generation changes with the final commit.
                with self._sync_gate:
                    self._check_sync(run)
                    db.commit()

    def initialize(self) -> None:
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError("健康数据库路径禁止使用符号链接")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(self.path, flags, 0o600)
        os.close(fd)
        with closing(self.connect()) as db, db:
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            _initialize_log(db)
            for table, columns in UPGRADE_COLUMNS.items():
                present = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for column, spec in columns.items():
                    if column not in present:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")
            # Earlier builds kept only a daily snapshot. Never seed it again over real segments.
            db.execute(
                """INSERT INTO sleep_segments(
                       segment_key, sleep_day, total_sleep_hours, deep_hours, core_hours,
                       rem_hours, awake_hours, efficiency_pct, bedtime_at, wakeup_at, source, updated_at
                   )
                   SELECT 'simple:' || sleep_day, sleep_day, total_sleep_hours, deep_hours, core_hours,
                          rem_hours, awake_hours, efficiency_pct, bedtime_at, wakeup_at, source, updated_at
                   FROM sleep_sessions AS s WHERE total_sleep_hours IS NOT NULL AND NOT EXISTS (
                       SELECT 1 FROM sleep_segments WHERE sleep_day=s.sleep_day
                   )"""
            )

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def get_webdav_seen(self) -> dict[str, dict[str, Any]]:
        with closing(self.connect()) as db:
            return {row["url"]: dict(row) for row in db.execute("SELECT * FROM webdav_seen")}

    def mark_webdav_seen(
        self, url: str, etag: str = "", last_modified: str = "", *, fail_count: int = 0,
        sync_run: SyncRun | None = None,
    ) -> None:
        with self._write(sync_run) as db:
            _mark_webdav_seen(db, url, etag, last_modified, fail_count)

    def webdav_failure_stats(self) -> dict[str, int]:
        with closing(self.connect()) as db:
            row = db.execute(
                """SELECT COUNT(*), COUNT(*) FILTER (WHERE next_retry_at > ?)
                   FROM webdav_seen WHERE status='failed'""",
                (time.time(),),
            ).fetchone()
            return {"failed": row[0], "retry_pending": row[1]}

    def ingest_json(
        self, raw: bytes, *, source: str, tz_name: str, sync_run: SyncRun | None = None,
        webdav_entry: tuple[str, str, str] | None = None,
    ) -> dict[str, int]:
        self._check_sync(sync_run)
        if not raw.strip():
            raise InputError("请求体为空，请发送健康数据 JSON")
        digest = hashlib.sha256(raw).hexdigest()
        source_key = webdav_entry[0] if webdav_entry else ""
        with closing(self.connect()) as db:
            duplicate = _is_latest(db, source, source_key, digest)
        if duplicate:
            if webdav_entry:
                self.mark_webdav_seen(*webdav_entry, sync_run=sync_run)
            return {"duplicate": 1, "days": 0, "sleep": 0, "workouts": 0}
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, RecursionError) as exc:
            raise InputError("无效的 JSON，请检查 UTF-8 编码和内容格式") from exc
        bundle = parse_payload(payload, tz_name=tz_name)
        return self.upsert_bundle(
            daily=bundle.daily,
            sleep=bundle.sleep,
            workouts=bundle.workouts,
            interval_records=bundle.interval_records,
            point_versions=bundle.point_versions,
            source=source,
            source_key=source_key,
            payload_sha256=digest,
            sync_run=sync_run,
            webdav_entry=webdav_entry,
        )

    def upsert_bundle(
        self,
        *,
        daily: dict[str, dict[str, Any]],
        sleep: dict[str, dict[str, Any]],
        workouts: list[dict[str, Any]],
        interval_records: list[dict[str, Any]] | None = None,
        point_versions: dict[tuple[str, str], PointVersion] | None = None,
        source: str,
        source_key: str = "",
        payload_sha256: str = "",
        sync_run: SyncRun | None = None,
        webdav_entry: tuple[str, str, str] | None = None,
    ) -> dict[str, int]:
        stamp = _now_iso()
        with self._write(sync_run) as db:
            if webdav_entry:
                _mark_webdav_seen(db, *webdav_entry)
            if payload_sha256 and _is_latest(db, source, source_key, payload_sha256):
                return {"duplicate": 1, "days": 0, "sleep": 0, "workouts": 0}

            touched_intervals: set[tuple[str, str]] = set()
            for item in interval_records or ():
                metric = item["metric"]
                if metric not in ("steps", "active_energy_kcal"):
                    continue
                previous = db.execute(
                    "SELECT day FROM hc_interval_records WHERE dedup_key=?", (item["dedup_key"],)
                ).fetchone()
                changed = db.execute(
                    """INSERT INTO hc_interval_records(
                           dedup_key, day, metric, value, record_updated_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(dedup_key) DO UPDATE SET
                           day = excluded.day,
                           value = excluded.value,
                           record_updated_at = COALESCE(excluded.record_updated_at, hc_interval_records.record_updated_at),
                           updated_at = excluded.updated_at
                       WHERE excluded.record_updated_at IS NULL OR hc_interval_records.record_updated_at IS NULL
                          OR excluded.record_updated_at >= hc_interval_records.record_updated_at""",
                    (
                        item["dedup_key"], item["day"], metric, item["value"],
                        item.get("record_updated_at"), stamp,
                    ),
                )
                if changed.rowcount:
                    touched_intervals.add((item["day"], metric))
                    if previous:
                        touched_intervals.add((previous["day"], metric))

            merged_daily = {day: dict(row) for day, row in daily.items()}
            for (day, metric), incoming in (point_versions or {}).items():
                current = db.execute(
                    """SELECT observed_at, record_updated_at FROM point_metric_versions
                       WHERE day=? AND metric=?""",
                    (day, metric),
                ).fetchone()
                version = point_version(tuple(current) if current else None, incoming)
                if version is None:
                    del merged_daily[day][metric]
                    if not merged_daily[day]:
                        del merged_daily[day]
                    continue
                db.execute(
                    """INSERT OR REPLACE INTO point_metric_versions(
                           day, metric, observed_at, record_updated_at
                       ) VALUES (?, ?, ?, ?)""",
                    (day, metric, *version),
                )
            for iday, metric in touched_intervals:
                total = db.execute(
                    "SELECT SUM(value) FROM hc_interval_records WHERE day=? AND metric=?",
                    (iday, metric),
                ).fetchone()[0]
                if total is not None:
                    total = round(total) if metric == "steps" else round(total, 2)
                merged_daily.setdefault(iday, {})[metric] = total

            for day, row in merged_daily.items():
                db.execute(
                    """INSERT INTO daily_metrics(
                           day, steps, active_energy_kcal, resting_heart_rate,
                           avg_heart_rate, hrv_ms, spo2_pct, weight_kg, source, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(day) DO UPDATE SET
                           steps = CASE WHEN ? THEN excluded.steps ELSE daily_metrics.steps END,
                           active_energy_kcal = CASE WHEN ? THEN excluded.active_energy_kcal ELSE daily_metrics.active_energy_kcal END,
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
                        "steps" in row,
                        "active_energy_kcal" in row,
                    ),
                )
                if None in row.values():
                    db.execute(
                        """DELETE FROM daily_metrics WHERE day=? AND COALESCE(
                               steps, active_energy_kcal, resting_heart_rate, avg_heart_rate,
                               hrv_ms, spo2_pct, weight_kg
                           ) IS NULL""",
                        (day,),
                    )

            sleep_days = set()
            for key, srow in sleep.items():
                previous = db.execute(
                    "SELECT sleep_day FROM sleep_segments WHERE segment_key=?", (key,)
                ).fetchone()
                changed = db.execute(
                    """INSERT INTO sleep_segments(
                           segment_key, sleep_day, total_sleep_hours, deep_hours, core_hours,
                           rem_hours, awake_hours, efficiency_pct, bedtime_at, wakeup_at,
                           source, record_updated_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(segment_key) DO UPDATE SET
                           sleep_day = excluded.sleep_day,
                           total_sleep_hours = excluded.total_sleep_hours,
                           deep_hours = excluded.deep_hours,
                           core_hours = excluded.core_hours,
                           rem_hours = excluded.rem_hours,
                           awake_hours = excluded.awake_hours,
                           efficiency_pct = excluded.efficiency_pct,
                           bedtime_at = excluded.bedtime_at,
                           wakeup_at = excluded.wakeup_at,
                           source = excluded.source,
                           record_updated_at = COALESCE(excluded.record_updated_at, sleep_segments.record_updated_at),
                           updated_at = excluded.updated_at
                       WHERE excluded.record_updated_at IS NULL OR sleep_segments.record_updated_at IS NULL
                          OR excluded.record_updated_at >= sleep_segments.record_updated_at""",
                    (
                        key,
                        srow["sleep_day"],
                        srow["total_sleep_hours"],
                        srow.get("deep_hours"),
                        srow.get("core_hours"),
                        srow.get("rem_hours"),
                        srow.get("awake_hours"),
                        srow.get("efficiency_pct"),
                        srow.get("bedtime_at"),
                        srow.get("wakeup_at"),
                        source,
                        srow.get("record_updated_at"),
                        stamp,
                    ),
                )
                if changed.rowcount:
                    sleep_days.add(srow["sleep_day"])
                    if previous:
                        sleep_days.add(previous["sleep_day"])
            for day in sleep_days:
                _rebuild_sleep(db, day, stamp)

            w_count = 0
            for w in workouts:
                changed = db.execute(
                    """INSERT INTO workouts(
                           dedup_key, day, workout_type, start_at, duration_min,
                           distance_km, energy_kcal, avg_hr, source, record_updated_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(dedup_key) DO UPDATE SET
                           day = excluded.day,
                           workout_type = excluded.workout_type,
                           start_at = excluded.start_at,
                           duration_min = excluded.duration_min,
                           distance_km = COALESCE(excluded.distance_km, workouts.distance_km),
                           energy_kcal = COALESCE(excluded.energy_kcal, workouts.energy_kcal),
                           avg_hr = COALESCE(excluded.avg_hr, workouts.avg_hr),
                           source = excluded.source,
                           record_updated_at = COALESCE(excluded.record_updated_at, workouts.record_updated_at),
                           updated_at = excluded.updated_at
                       WHERE excluded.record_updated_at IS NULL OR workouts.record_updated_at IS NULL
                          OR excluded.record_updated_at >= workouts.record_updated_at""",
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
                        w.get("record_updated_at"),
                        stamp,
                    ),
                )
                w_count += changed.rowcount

            if payload_sha256:
                db.execute(
                    """INSERT INTO ingest_log(
                           payload_sha256, source, source_key, imported_days, imported_sleep,
                           imported_workouts, created_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (payload_sha256, source, source_key, len(merged_daily), len(sleep_days), w_count, stamp),
                )
        return {"duplicate": 0, "days": len(merged_daily), "sleep": len(sleep_days), "workouts": w_count}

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
