"""Private SQLite storage with atomic writes and field-wise source precedence."""

import json
import os
import sqlite3
import stat
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from itertools import islice

from .adapters import CUMULATIVE, METRICS, InputError

PRIORITY = {"shortcut": 10, "hae": 20, "export_xml": 30}
GOALS = {
    "daily_steps": "steps",
    "weekly_running_km": "km",
    "weekly_workouts": "workouts",
    "daily_sleep_hours": "h",
    "target_weight_kg": "kg",
}
METRIC_COLUMNS = ", ".join(
    f"{key} {'INTEGER' if key in CUMULATIVE - {'active_energy_kcal', 'basal_energy_kcal'} else 'REAL'}"
    for key in METRICS
)
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS daily_metrics (
    day TEXT PRIMARY KEY, {METRIC_COLUMNS}, source_priority INTEGER NOT NULL,
    last_source TEXT NOT NULL, updated_at TEXT NOT NULL, field_priorities_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, dedup_key TEXT NOT NULL UNIQUE, external_id TEXT,
    workout_day TEXT NOT NULL, workout_type TEXT NOT NULL, raw_type TEXT NOT NULL,
    start_at TEXT NOT NULL, end_at TEXT NOT NULL, duration_sec INTEGER NOT NULL,
    distance_km REAL, active_energy_kcal REAL, avg_heart_rate REAL, max_heart_rate REAL,
    avg_pace_sec_per_km REAL, hr_zones_json TEXT, metadata_json TEXT,
    source TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workouts_day_type ON workouts(workout_day DESC, workout_type);
CREATE INDEX IF NOT EXISTS idx_workouts_external_id ON workouts(external_id)
    WHERE external_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS sleep_sessions (
    sleep_day TEXT PRIMARY KEY, dedup_key TEXT NOT NULL, bedtime_at TEXT, wakeup_at TEXT,
    in_bed_hours REAL, total_sleep_hours REAL NOT NULL, deep_hours REAL, core_hours REAL,
    rem_hours REAL, awake_hours REAL, efficiency_pct REAL,
    source_priority INTEGER NOT NULL, source TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fitness_goals (
    goal_key TEXT PRIMARY KEY, target_value REAL NOT NULL, unit TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ingest_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, payload_sha256 TEXT NOT NULL,
    source_type TEXT NOT NULL, received_at TEXT NOT NULL, metrics_upserted INTEGER NOT NULL,
    workouts_upserted INTEGER NOT NULL, sleep_upserted INTEGER NOT NULL,
    skipped_count INTEGER NOT NULL, status TEXT NOT NULL, error_summary TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ingest_batches_sha ON ingest_batches(payload_sha256, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_ingest_recent_success ON ingest_batches(received_at DESC)
    WHERE status IN ('ok', 'partial');
CREATE TABLE IF NOT EXISTS remote_cursors (
    source_key TEXT NOT NULL, item_key TEXT NOT NULL, etag TEXT NOT NULL,
    last_modified TEXT NOT NULL, content_sha256 TEXT NOT NULL, status TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0, synced_at TEXT NOT NULL,
    PRIMARY KEY (source_key, item_key)
);
CREATE INDEX IF NOT EXISTS idx_remote_cursors_synced ON remote_cursors(source_key, synced_at DESC);
"""


def now():
    return datetime.now(UTC)


def rows(cursor):
    return [dict(row) for row in cursor]


class Store:
    def __init__(self, directory):
        self.directory = directory
        self.path = directory / "apple_health.db"

    def initialize(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        fd = os.open(
            self.path, os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR, 0o600
        )
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("健康数据库须为普通文件")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(SCHEMA)

    @contextmanager
    def connect(self, *, write=False, timeout=5):
        connection = sqlite3.connect(self.path, timeout=timeout)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
        finally:
            connection.close()

    def ingest(
        self, payload_hash, batch, cancelled, *, chunk_size=None, connection=None
    ):
        source, stamp = batch.source, now()
        updated = stamp.isoformat()
        priority = PRIORITY[source]
        counts = dict(metrics_upserted=0, workouts_upserted=0, sleep_upserted=0)
        usable = False

        def already_ingested(connection):
            return (
                connection.execute(
                    "SELECT 1 FROM ingest_batches WHERE payload_sha256=? AND source_type=? "
                    "AND received_at>=? AND status IN ('ok', 'partial') LIMIT 1",
                    (payload_hash, source, (stamp - timedelta(hours=24)).isoformat()),
                ).fetchone()
                is not None
            )

        def apply_rows(connection, pending):
            nonlocal usable
            for kind, row in pending:
                check_cancelled(cancelled)
                usable = True
                if kind == "metrics_upserted":
                    day, metrics = row
                    changed = merge_metrics(
                        connection, day, metrics, source, priority, updated
                    )
                elif kind == "workouts_upserted":
                    changed = merge_workout(connection, row, source, updated)
                else:
                    day, item = row
                    changed = merge_sleep(
                        connection, day, item, source, priority, updated
                    )
                counts[kind] += changed

        def finish(connection):
            check_cancelled(cancelled)
            status = ("partial" if batch.skipped else "ok") if usable else "error"
            error = "" if usable else "没有可写入的健康数据"
            connection.execute(
                """INSERT INTO ingest_batches (payload_sha256,source_type,received_at,
                   metrics_upserted,workouts_upserted,sleep_upserted,skipped_count,status,error_summary)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    payload_hash,
                    source,
                    now().isoformat(),
                    *counts.values(),
                    batch.skipped,
                    status,
                    error,
                ),
            )
            result = {
                "ok": usable,
                "duplicate": False,
                "source": source,
                **counts,
                "status": status,
                "skipped_count": batch.skipped,
            }
            if error:
                result["error"] = error
            return result

        duplicate = {"ok": True, "duplicate": True, "source": source, **counts}
        pending = batch_rows(batch)
        check_cancelled(cancelled)
        if chunk_size is None:
            # Keep the webhook atomic and report writer contention promptly.
            writer = (
                nullcontext(connection)
                if connection is not None
                else self.connect(write=True, timeout=0.25)
            )
            with writer as connection:
                if already_ingested(connection):
                    return duplicate
                apply_rows(connection, pending)
                return finish(connection)

        with self.connect() as connection:
            if already_ingested(connection):
                return duplicate
        # Read staging rows outside the writer lock. Record success only once
        # all chunks commit, so an interrupted import can be replayed.
        while chunk := list(islice(pending, chunk_size)):
            with self.connect(write=True) as connection:
                apply_rows(connection, chunk)
        with self.connect(write=True) as connection:
            return finish(connection)

    def remote_cursor(self, source, item):
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM remote_cursors WHERE source_key=? AND item_key=?",
                (source, item),
            ).fetchone()
            return dict(row) if row else {}

    def last_remote_success(self, source):
        with self.connect() as connection:
            row = connection.execute(
                """SELECT synced_at FROM remote_cursors WHERE source_key=?
                   AND status IN ('ok','duplicate') ORDER BY synced_at DESC LIMIT 1""",
                (source,),
            ).fetchone()
            return row["synced_at"] if row else None

    def remote_cursors(self, source):
        with self.connect() as connection:
            return {
                row["item_key"]: dict(row)
                for row in connection.execute(
                    "SELECT * FROM remote_cursors WHERE source_key=?", (source,)
                )
            }

    def ingest_remote(self, source, item, etag, modified, digest, batch, cancelled):
        with self.connect(write=True, timeout=0.25) as connection:
            check_cancelled(cancelled)
            previous = connection.execute(
                "SELECT * FROM remote_cursors WHERE source_key=? AND item_key=?",
                (source, item),
            ).fetchone()
            if previous and (
                previous["content_sha256"] == digest
                or (previous["etag"] and previous["etag"] == etag)
            ):
                status = "error" if previous["status"] == "error" else "duplicate"
            elif batch is None:
                status = "error"
                connection.execute(
                    """INSERT INTO ingest_batches (payload_sha256,source_type,received_at,
                       metrics_upserted,workouts_upserted,sleep_upserted,skipped_count,status,error_summary)
                       VALUES (?,?,?,0,0,0,1,'error','远端健康数据格式无效')""",
                    (digest, source.split(":", 1)[0], now().isoformat()),
                )
            else:
                result = self.ingest(digest, batch, cancelled, connection=connection)
                status = (
                    ("duplicate" if result["duplicate"] else "ok")
                    if result["ok"]
                    else "error"
                )
            check_cancelled(cancelled)
            connection.execute(
                """INSERT INTO remote_cursors VALUES (?,?,?,?,?,?,0,?)
                   ON CONFLICT(source_key,item_key) DO UPDATE SET etag=excluded.etag,
                   last_modified=excluded.last_modified, content_sha256=excluded.content_sha256,
                   status=excluded.status, archived=0, synced_at=excluded.synced_at""",
                (source, item, etag, modified, digest, status, now().isoformat()),
            )
            return status

    def mark_archived(self, source, item):
        with self.connect(write=True, timeout=0.25) as connection:
            connection.execute(
                "UPDATE remote_cursors SET archived=1 WHERE source_key=? AND item_key=?",
                (source, item),
            )

    def trim_remote(self, source):
        # Relay IDs can be redelivered through the full KV lifetime. Keep all
        # live IDs even during bursts, and expire their cursors after eight days.
        with self.connect(write=True, timeout=0.25) as connection:
            if source.startswith("reverse_bark:"):
                connection.execute(
                    "DELETE FROM remote_cursors WHERE source_key=? AND synced_at<?",
                    (source, (now() - timedelta(days=8)).isoformat()),
                )
            else:
                connection.execute(
                    """DELETE FROM remote_cursors WHERE rowid IN
                       (SELECT rowid FROM remote_cursors WHERE source_key=?
                        ORDER BY synced_at DESC, rowid DESC LIMIT -1 OFFSET 5000)""",
                    (source,),
                )

    def goal(self, action, key, value):
        with self.connect(write=action != "list") as connection:
            if action == "set":
                connection.execute(
                    """INSERT INTO fitness_goals (goal_key,target_value,unit,enabled,updated_at)
                    VALUES (?,?,?,1,?) ON CONFLICT(goal_key) DO UPDATE SET
                    target_value=excluded.target_value, enabled=1, updated_at=excluded.updated_at""",
                    (key, value, GOALS[key], now().isoformat()),
                )
            if action == "disable":
                connection.execute(
                    "UPDATE fitness_goals SET enabled=0,updated_at=? WHERE goal_key=?",
                    (now().isoformat(), key),
                )
            return rows(
                connection.execute("SELECT * FROM fitness_goals ORDER BY goal_key")
            )

    def verify(self):
        with self.connect() as connection:
            return connection.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"

    def last_success(self):
        with self.connect() as connection:
            row = connection.execute(
                "SELECT received_at FROM ingest_batches WHERE status IN ('ok','partial') "
                "ORDER BY received_at DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None

    @staticmethod
    def is_stale(latest):
        return latest is None or now() - datetime.fromisoformat(latest) > timedelta(
            hours=48
        )

    def status(self):
        with self.connect() as connection:
            sources = rows(
                connection.execute(
                    """SELECT source_type, COUNT(*) AS batches,
                   SUM(CASE WHEN status IN ('ok','partial') THEN 1 ELSE 0 END) AS successful,
                   MAX(CASE WHEN status IN ('ok','partial') THEN received_at END) AS latest_success
                   FROM ingest_batches GROUP BY source_type ORDER BY source_type"""
                )
            )
            coverage = dict(
                connection.execute(
                    """SELECT MIN(first_day) AS first_day, MAX(last_day) AS last_day FROM (
                    SELECT MIN(day) first_day, MAX(day) last_day FROM daily_metrics UNION ALL
                    SELECT MIN(workout_day), MAX(workout_day) FROM workouts UNION ALL
                    SELECT MIN(sleep_day), MAX(sleep_day) FROM sleep_sessions)"""
                ).fetchone()
            )
        latest = max(
            (row["latest_success"] for row in sources if row["latest_success"]),
            default=None,
        )
        return {
            "last_success": latest,
            "sources": sources,
            "coverage": coverage,
            "stale": self.is_stale(latest),
        }


def batch_rows(batch):
    for day, metrics in batch.metric_rows():
        if metrics:
            yield "metrics_upserted", (day, metrics)
    for item in batch.workout_rows():
        yield "workouts_upserted", item
    for row in batch.sleep_rows():
        yield "sleep_upserted", row


def check_cancelled(cancelled):
    if cancelled.is_set():
        raise InputError("同步已取消")


def upsert(connection, table, conflict, row):
    # Table names, keys and columns are supplied solely by the plugin.
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    assignments = ", ".join(f"{key}=excluded.{key}" for key in row if key != conflict)
    connection.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT({conflict}) DO UPDATE SET {assignments}",
        tuple(row.values()),
    )


def merge_metrics(connection, day, metrics, source, priority, stamp):
    existing = connection.execute(
        "SELECT * FROM daily_metrics WHERE day=?", (day,)
    ).fetchone()
    priorities = json.loads(existing["field_priorities_json"]) if existing else {}
    changes = {}
    for key, value in metrics.items():
        previous_priority = priorities.get(key, 0)
        if value is None or priority < previous_priority:
            continue
        if (
            key in CUMULATIVE
            and priority == previous_priority
            and existing is not None
            and existing[key] is not None
        ):
            value = max(existing[key], value)
        changes[key] = value
        priorities[key] = priority
    if not changes:
        return 0
    upsert(
        connection,
        "daily_metrics",
        "day",
        {
            "day": day,
            **changes,
            "source_priority": max(priorities.values()),
            "last_source": source,
            "updated_at": stamp,
            "field_priorities_json": json.dumps(priorities, sort_keys=True),
        },
    )
    return 1


def merge_workout(connection, item, source, stamp):
    current = connection.execute(
        """SELECT * FROM workouts WHERE dedup_key=? OR
           (external_id IS NOT NULL AND external_id=?) ORDER BY dedup_key=? DESC LIMIT 1""",
        (item["dedup_key"], item["external_id"], item["dedup_key"]),
    ).fetchone()
    if current:
        changes = dict(current)
        item = {key: value for key, value in item.items() if value is not None}
        if PRIORITY[source] >= PRIORITY[current["source"]]:
            changes.update(item)
            changes["source"] = source
        else:
            changes.update(
                {key: value for key, value in item.items() if changes[key] is None}
            )
        changes.pop("id")
        changes["dedup_key"] = current["dedup_key"]
        if changes["distance_km"] and changes["workout_type"] in {"running", "walking"}:
            changes["avg_pace_sec_per_km"] = round(
                changes["duration_sec"] / changes["distance_km"], 1
            )
        else:
            changes["avg_pace_sec_per_km"] = None
        upsert(connection, "workouts", "dedup_key", changes | {"updated_at": stamp})
    else:
        upsert(
            connection,
            "workouts",
            "dedup_key",
            item | {"source": source, "updated_at": stamp},
        )
    return 1


def merge_sleep(connection, day, item, source, priority, stamp):
    current = connection.execute(
        "SELECT * FROM sleep_sessions WHERE sleep_day=?", (day,)
    ).fetchone()
    if current:
        if current["source_priority"] > priority:
            return 0
        if (
            current["source_priority"] == priority
            and current["total_sleep_hours"] > item["total_sleep_hours"]
        ):
            return 0
    changes = dict.fromkeys(
        (
            "bedtime_at",
            "wakeup_at",
            "in_bed_hours",
            "deep_hours",
            "core_hours",
            "rem_hours",
            "awake_hours",
            "efficiency_pct",
        )
    )
    changes.update(item)
    upsert(
        connection,
        "sleep_sessions",
        "sleep_day",
        changes
        | {
            "source": source,
            "source_priority": priority,
            "updated_at": stamp,
        },
    )
    return 1
