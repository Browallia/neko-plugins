"""SQLite persistence for watch bindings, mechanical cursors, and two-phase event delivery.

Only 2 tables:
- forge_watches: WorkRef <-> target_id ownership + mechanical cursors.
- forge_events: idempotent 3-state transport queue (pending -> delivered -> done).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .types import ForgeEvent, ItemSnapshot, WorkRef


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


class ForgeStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connect(write=True) as db:
            self._ensure_schema(db)

    @contextmanager
    def connect(self, *, write: bool = False):
        with closing(sqlite3.connect(self.db_path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def _ensure_schema(self, db: sqlite3.Connection) -> None:
        db.execute(
            """CREATE TABLE IF NOT EXISTS forge_watches (
                ref_key TEXT PRIMARY KEY,
                target_id TEXT NOT NULL,
                forge TEXT NOT NULL,
                host TEXT NOT NULL,
                repo TEXT NOT NULL,
                kind TEXT NOT NULL,
                iid INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                item_created_at TEXT NOT NULL DEFAULT '',
                last_updated_at TEXT NOT NULL DEFAULT '',
                last_note_id INTEGER NOT NULL DEFAULT 0,
                last_review_note_id INTEGER NOT NULL DEFAULT 0,
                last_head_sha TEXT NOT NULL DEFAULT '',
                last_ci_status TEXT NOT NULL DEFAULT '',
                last_state TEXT NOT NULL DEFAULT '',
                last_unmergeable INTEGER NOT NULL DEFAULT 0,
                project_id INTEGER,
                parent_ref_key TEXT NOT NULL DEFAULT '',
                auto_discovered INTEGER NOT NULL DEFAULT 0,
                ignored INTEGER NOT NULL DEFAULT 0,
                assignees_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        cols = {r[1] for r in db.execute("PRAGMA table_info(forge_watches)")}
        if "ignored" not in cols:
            db.execute(
                "ALTER TABLE forge_watches ADD COLUMN ignored INTEGER NOT NULL DEFAULT 0"
            )
        if "assignees_json" not in cols:
            db.execute(
                "ALTER TABLE forge_watches ADD COLUMN assignees_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "last_review_note_id" not in cols:
            db.execute(
                "ALTER TABLE forge_watches ADD COLUMN last_review_note_id INTEGER NOT NULL DEFAULT 0"
            )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_watches_target ON forge_watches(target_id)"
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS forge_events (
                event_key TEXT PRIMARY KEY,
                target_id TEXT NOT NULL,
                ref_key TEXT NOT NULL,
                kind TEXT NOT NULL,
                summary TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                delivered_at TEXT,
                handled_at TEXT
            )"""
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_status_target ON forge_events(status, target_id, created_at)"
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS forge_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )

    def get_meta(self, key: str, default: str = "") -> str:
        with self.connect() as db:
            row = db.execute("SELECT value FROM forge_meta WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def has_meta(self, key: str) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT 1 FROM forge_meta WHERE key=?", (key,)).fetchone()
            return row is not None

    def set_meta(self, key: str, value: str) -> None:
        with self.connect(write=True) as db:
            db.execute(
                """INSERT INTO forge_meta(key, value) VALUES(?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (key, value),
            )

    def upsert_watch(
        self,
        ref: WorkRef,
        target_id: str,
        *,
        snapshot: ItemSnapshot | None = None,
        last_note_id: int = 0,
        last_review_note_id: int = 0,
        parent_ref_key: str = "",
        auto_discovered: bool = False,
    ) -> dict[str, Any]:
        now = utc_now()
        with self.connect(write=True) as db:
            existing = db.execute(
                "SELECT * FROM forge_watches WHERE ref_key=?", (ref.key,)
            ).fetchone()
            if existing:
                db.execute(
                    """UPDATE forge_watches SET target_id=?, ignored=0, updated_at=? WHERE ref_key=?""",
                    (target_id, now, ref.key),
                )
                row = db.execute(
                    "SELECT * FROM forge_watches WHERE ref_key=?", (ref.key,)
                ).fetchone()
                return dict(row)
            db.execute(
                """INSERT INTO forge_watches(
                    ref_key, target_id, forge, host, repo, kind, iid,
                    title, item_created_at, last_updated_at, last_note_id,
                    last_review_note_id, last_head_sha, last_ci_status, last_state, last_unmergeable,
                    project_id, parent_ref_key, auto_discovered, assignees_json, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ref.key,
                    target_id,
                    ref.forge,
                    ref.host,
                    ref.repo,
                    ref.kind,
                    ref.iid,
                    snapshot.title if snapshot else "",
                    snapshot.created_at if snapshot else "",
                    snapshot.updated_at if snapshot else "",
                    max(0, int(last_note_id)),
                    max(0, int(last_review_note_id)),
                    snapshot.head_sha if snapshot else "",
                    snapshot.pipeline_status if snapshot else "",
                    snapshot.state if snapshot else "",
                    int(bool(snapshot.unmergeable)) if snapshot else 0,
                    snapshot.project_id if snapshot else None,
                    parent_ref_key,
                    int(bool(auto_discovered)),
                    json.dumps(list(snapshot.assignees)) if snapshot else "[]",
                    now,
                    now,
                ),
            )
            row = db.execute(
                "SELECT * FROM forge_watches WHERE ref_key=?", (ref.key,)
            ).fetchone()
            return dict(row)

    def remove_watch(self, ref_key: str, *, target_id: str | None = None) -> bool:
        with self.connect(write=True) as db:
            if target_id is not None:
                cur = db.execute(
                    """UPDATE forge_watches SET ignored=1, updated_at=?
                       WHERE ref_key=? AND target_id=? AND ignored=0""",
                    (utc_now(), ref_key, target_id),
                )
            else:
                cur = db.execute(
                    """UPDATE forge_watches SET ignored=1, updated_at=?
                       WHERE ref_key=? AND ignored=0""",
                    (utc_now(), ref_key),
                )
            return cur.rowcount > 0

    def list_watches(
        self, *, target_id: str | None = None, include_ignored: bool = False
    ) -> list[dict[str, Any]]:
        where_ignored = "" if include_ignored else "ignored=0"
        with self.connect() as db:
            if target_id is not None:
                clause = f"target_id=? AND {where_ignored}" if where_ignored else "target_id=?"
                rows = db.execute(
                    f"SELECT * FROM forge_watches WHERE {clause} ORDER BY created_at ASC",
                    (target_id,),
                ).fetchall()
            else:
                clause = f"WHERE {where_ignored}" if where_ignored else ""
                rows = db.execute(
                    f"SELECT * FROM forge_watches {clause} ORDER BY target_id ASC, created_at ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    def find_watch(
        self, ref_key: str, *, include_ignored: bool = False
    ) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM forge_watches WHERE ref_key=?", (ref_key,)
            ).fetchone()
            if not row:
                return None
            if not include_ignored and row["ignored"]:
                return None
            return dict(row)

    def advance_watch_and_enqueue(
        self,
        ref_key: str,
        *,
        snapshot: ItemSnapshot,
        new_last_note_id: int,
        new_last_review_note_id: int = 0,
        events: list[ForgeEvent],
        discovered_children: list[tuple[WorkRef, str, ItemSnapshot, int]] = (),
    ) -> list[ForgeEvent]:
        """Atomically advance cursors, register discovered child MRs, and enqueue new events."""
        now = utc_now()
        inserted: list[ForgeEvent] = []
        with self.connect(write=True) as db:
            db.execute(
                """UPDATE forge_watches
                   SET title=?, item_created_at=CASE WHEN item_created_at='' THEN ? ELSE item_created_at END,
                       last_updated_at=?, last_note_id=max(last_note_id, ?),
                       last_review_note_id=max(last_review_note_id, ?),
                       last_head_sha=?, last_ci_status=?, last_state=?,
                       last_unmergeable=?, project_id=COALESCE(?, project_id),
                       assignees_json=CASE WHEN ? != '[]' THEN ? ELSE assignees_json END,
                       updated_at=?
                   WHERE ref_key=?""",
                (
                    snapshot.title,
                    snapshot.created_at,
                    snapshot.updated_at,
                    int(new_last_note_id),
                    int(new_last_review_note_id),
                    snapshot.head_sha,
                    snapshot.pipeline_status,
                    snapshot.state,
                    int(bool(snapshot.unmergeable)),
                    snapshot.project_id,
                    json.dumps(list(snapshot.assignees)),
                    json.dumps(list(snapshot.assignees)),
                    now,
                    ref_key,
                ),
            )
            for child_ref, target_id, child_snap, child_note_id in discovered_children:
                db.execute(
                    """INSERT OR IGNORE INTO forge_watches(
                        ref_key, target_id, forge, host, repo, kind, iid,
                        title, item_created_at, last_updated_at, last_note_id,
                        last_head_sha, last_ci_status, last_state, last_unmergeable,
                        project_id, parent_ref_key, auto_discovered, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        child_ref.key,
                        target_id,
                        child_ref.forge,
                        child_ref.host,
                        child_ref.repo,
                        child_ref.kind,
                        child_ref.iid,
                        child_snap.title,
                        child_snap.created_at,
                        child_snap.updated_at,
                        max(0, int(child_note_id)),
                        child_snap.head_sha,
                        child_snap.pipeline_status,
                        child_snap.state,
                        int(bool(child_snap.unmergeable)),
                        child_snap.project_id,
                        ref_key,
                        1,
                        now,
                        now,
                    ),
                )
            for event in events:
                cur = db.execute(
                    """INSERT OR IGNORE INTO forge_events(
                        event_key, target_id, ref_key, kind, summary, payload_json,
                        status, attempts, created_at
                    ) VALUES(?,?,?,?,?,?,'pending',0,?)""",
                    (
                        event.event_key,
                        event.target_id,
                        event.ref.key,
                        event.kind,
                        event.summary,
                        json.dumps(event.payload, ensure_ascii=False),
                        event.created_at or now,
                    ),
                )
                if cur.rowcount > 0:
                    inserted.append(event)
        return inserted

    def enqueue_events(self, events: list[ForgeEvent]) -> list[ForgeEvent]:
        if not events:
            return []
        now = utc_now()
        inserted: list[ForgeEvent] = []
        with self.connect(write=True) as db:
            for event in events:
                cur = db.execute(
                    """INSERT OR IGNORE INTO forge_events(
                        event_key, target_id, ref_key, kind, summary, payload_json,
                        status, attempts, created_at
                    ) VALUES(?,?,?,?,?,?,'pending',0,?)""",
                    (
                        event.event_key,
                        event.target_id,
                        event.ref.key,
                        event.kind,
                        event.summary,
                        json.dumps(event.payload, ensure_ascii=False),
                        event.created_at or now,
                    ),
                )
                if cur.rowcount > 0:
                    inserted.append(event)
        return inserted

    def pending_events(
        self,
        *,
        target_id: str | None = None,
        max_attempts: int = 2,
        redeliver_after_sec: int = 600,
    ) -> list[dict[str, Any]]:
        stale_cutoff = (
            datetime.now(UTC) - timedelta(seconds=max(0, redeliver_after_sec))
        ).isoformat()
        ready_clause = (
            "(status='pending' OR (status='delivered' AND COALESCE(delivered_at, '') <= ?))"
        )
        with self.connect() as db:
            if target_id is not None:
                rows = db.execute(
                    f"""SELECT * FROM forge_events
                        WHERE {ready_clause}
                          AND target_id=? AND attempts < ?
                        ORDER BY created_at ASC""",
                    (stale_cutoff, target_id, max_attempts),
                ).fetchall()
            else:
                rows = db.execute(
                    f"""SELECT * FROM forge_events
                        WHERE {ready_clause}
                          AND attempts < ?
                        ORDER BY target_id ASC, created_at ASC""",
                    (stale_cutoff, max_attempts),
                ).fetchall()
            return [
                {**dict(r), "payload": json.loads(r["payload_json"])}
                for r in rows
            ]

    def has_active_delivery(self, target_id: str, *, cooldown_sec: int = 600) -> bool:
        """True when a batch is still in flight on target_id within the cooldown window."""
        if not target_id or cooldown_sec <= 0:
            return False
        cutoff = (datetime.now(UTC) - timedelta(seconds=cooldown_sec)).isoformat()
        with self.connect() as db:
            row = db.execute(
                """SELECT 1 FROM forge_events
                   WHERE target_id=? AND status='delivered'
                     AND COALESCE(delivered_at, '') > ?
                   LIMIT 1""",
                (target_id, cutoff),
            ).fetchone()
            return row is not None

    def recently_woken(self, target_id: str, *, min_interval_sec: int = 300) -> bool:
        """True when target_id was already woken within min_interval_sec (project debounce)."""
        if not target_id or min_interval_sec <= 0:
            return False
        cutoff = (datetime.now(UTC) - timedelta(seconds=min_interval_sec)).isoformat()
        with self.connect() as db:
            row = db.execute(
                """SELECT 1 FROM forge_events
                   WHERE target_id=? AND COALESCE(delivered_at, '') > ?
                   LIMIT 1""",
                (target_id, cutoff),
            ).fetchone()
            return row is not None

    def mark_retryable(self, event_keys: list[str]) -> int:
        """Return failed delivered events back to pending for immediate retry (preserving attempts)."""
        if not event_keys:
            return 0
        with self.connect(write=True) as db:
            cur = db.executemany(
                """UPDATE forge_events
                   SET status='pending', delivered_at=NULL
                   WHERE event_key=? AND status='delivered'""",
                [(key,) for key in event_keys],
            )
            return cur.rowcount

    def mark_delivered(self, event_keys: list[str]) -> int:
        if not event_keys:
            return 0
        now = utc_now()
        with self.connect(write=True) as db:
            cur = db.executemany(
                """UPDATE forge_events
                   SET status='delivered', attempts=attempts+1, delivered_at=?
                   WHERE event_key=? AND status!='done'""",
                [(now, key) for key in event_keys],
            )
            return cur.rowcount

    def mark_done(self, event_keys: list[str]) -> int:
        if not event_keys:
            return 0
        now = utc_now()
        with self.connect(write=True) as db:
            cur = db.executemany(
                """UPDATE forge_events
                   SET status='done', handled_at=?
                   WHERE event_key=?""",
                [(now, key) for key in event_keys],
            )
            return cur.rowcount

    def exhausted_events(self, *, max_attempts: int = 2) -> list[dict[str, Any]]:
        """Only assigned target deliveries can be exhausted; unassigned inbox items are surfaced once."""
        with self.connect() as db:
            rows = db.execute(
                """SELECT * FROM forge_events
                   WHERE status!='done' AND target_id!='' AND attempts >= ?
                   ORDER BY created_at ASC""",
                (max_attempts,),
            ).fetchall()
            return [
                {**dict(r), "payload": json.loads(r["payload_json"])}
                for r in rows
            ]

    def reset_for_retry(self, event_keys: list[str]) -> int:
        """Reset exhausted events back to pending with attempts=0 for one explicit user retry."""
        if not event_keys:
            return 0
        with self.connect(write=True) as db:
            cur = db.executemany(
                """UPDATE forge_events
                   SET status='pending', attempts=0, delivered_at=NULL
                   WHERE event_key=? AND status!='done'""",
                [(key,) for key in event_keys],
            )
            return cur.rowcount

    def counts(self) -> dict[str, int]:
        with self.connect() as db:
            watches = db.execute(
                "SELECT COUNT(*) FROM forge_watches WHERE ignored=0"
            ).fetchone()[0]
            pending = db.execute(
                "SELECT COUNT(*) FROM forge_events WHERE status!='done'"
            ).fetchone()[0]
            unassigned = db.execute(
                "SELECT COUNT(*) FROM forge_events WHERE status!='done' AND target_id=''"
            ).fetchone()[0]
            return dict(watches=watches, pending=pending, unassigned=unassigned)
