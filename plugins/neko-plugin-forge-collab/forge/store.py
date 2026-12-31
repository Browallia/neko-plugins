"""SQLite persistence for watch bindings, mechanical cursors, and two-phase event delivery.

- forge_watches: WorkRef <-> target_id ownership + mechanical cursors.
- forge_branch_watches: branch anchors before a remote review exists.
- forge_meta: per-source inbox watermarks and per-owner wakeup state.
- forge_events: idempotent 3-state transport queue (pending -> delivered -> done).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from .types import (
    INTENTS,
    ForgeEvent,
    ItemSnapshot,
    WorkRef,
    owner_key,
    safe_text,
    valid_branch,
    validate_repo,
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _aliases(target: str) -> tuple[str, str]:
    key = owner_key(target)
    return key, key.removeprefix("project:")


class ForgeStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connect(write=True) as db:
            self._ensure_schema(db)
            # Older versions counted showing an inbox card as a delivery attempt.
            db.execute("""UPDATE forge_events SET status='pending', attempts=0, delivered_at=NULL
                          WHERE target_id='' AND status='delivered'""")

            # Existing records (including pre-upgrade cards) stay accessible without replaying.
            db.execute("""INSERT OR IGNORE INTO forge_meta(key, value)
                SELECT 'inbox_seen', json_group_array(event_key) FROM forge_events
                WHERE target_id='' AND status!='done'""")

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
        db.execute("""CREATE TABLE IF NOT EXISTS forge_followups (
            request_id TEXT PRIMARY KEY, target_id TEXT NOT NULL, refs TEXT NOT NULL,
            followup_id TEXT NOT NULL UNIQUE, retired INTEGER NOT NULL DEFAULT 0)""")
        if "pending_followup" not in cols:
            db.execute("ALTER TABLE forge_watches ADD COLUMN pending_followup TEXT NOT NULL DEFAULT ''")
        if "followup_id" not in cols:
            db.execute("ALTER TABLE forge_watches ADD COLUMN followup_id TEXT NOT NULL DEFAULT ''")
        db.execute("CREATE INDEX IF NOT EXISTS idx_watch_active_ref ON forge_watches(followup_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_watch_pending_ref ON forge_watches(pending_followup)")
        if "follow_mode" not in cols:
            db.execute("ALTER TABLE forge_watches ADD COLUMN follow_mode TEXT NOT NULL DEFAULT ''")
            db.execute("""UPDATE forge_watches SET follow_mode='once'
                          WHERE target_id LIKE 'notify:%' OR target_id LIKE 'personal:%'""")
        if "last_pipeline_id" not in cols:
            db.execute("ALTER TABLE forge_watches ADD COLUMN last_pipeline_id TEXT NOT NULL DEFAULT ''")
        if "ignored" not in cols:
            db.execute("ALTER TABLE forge_watches ADD COLUMN ignored INTEGER NOT NULL DEFAULT 0")
        if "assignees_json" not in cols:
            db.execute("ALTER TABLE forge_watches ADD COLUMN assignees_json TEXT NOT NULL DEFAULT '[]'")
        if "last_review_note_id" not in cols:
            db.execute(
                "ALTER TABLE forge_watches ADD COLUMN last_review_note_id INTEGER NOT NULL DEFAULT 0"
            )
        if "last_review_id" not in cols:
            db.execute("ALTER TABLE forge_watches ADD COLUMN last_review_id INTEGER NOT NULL DEFAULT 0")
        if "intent" not in cols:
            # Empty means infer on the first successful poll, even on unchanged V1 rows.
            db.execute("ALTER TABLE forge_watches ADD COLUMN intent TEXT NOT NULL DEFAULT ''")
        if "last_notes_count" not in cols:
            db.execute(
                "ALTER TABLE forge_watches ADD COLUMN last_notes_count INTEGER NOT NULL DEFAULT -1"
            )
        db.execute(
            """CREATE TABLE IF NOT EXISTS forge_branch_watches (
                forge TEXT NOT NULL, host TEXT NOT NULL, repo TEXT NOT NULL,
                branch TEXT NOT NULL, target_id TEXT NOT NULL,
                intent TEXT NOT NULL DEFAULT 'own_pr',
                upgraded_ref_key TEXT NOT NULL DEFAULT '',
                ignored INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(forge,host,repo,branch,target_id)
            )"""
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_watches_target ON forge_watches(target_id)")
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
        if "delivery_id" not in {row[1] for row in db.execute("PRAGMA table_info(forge_events)")}:
            db.execute("ALTER TABLE forge_events ADD COLUMN delivery_id TEXT NOT NULL DEFAULT ''")
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_status_target ON forge_events(status, target_id, created_at)"
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS forge_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )

    def get_meta(self, key: str, default: str | None = "") -> str | None:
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

    def save_inbox_pr_observations(self, seen, heads):
        with self.connect(write=True) as db:
            db.executemany("INSERT OR REPLACE INTO forge_meta VALUES(?,?)", (
                ("inbox_seen", json.dumps(sorted(seen))),
                ("inbox_pr_heads", json.dumps(heads)),
            ))

    def finish_analysis(self, seen):
        with self.connect(write=True) as db:
            db.execute("INSERT OR REPLACE INTO forge_meta VALUES('inbox_seen',?)", (json.dumps(sorted(seen)),))
            db.execute("DELETE FROM forge_meta WHERE key='inbox_analyzing'")

    def woke_intents(self, target_id: str) -> set[str]:
        return set(json.loads(self.get_meta(f"woke_intents:{owner_key(target_id)}", "[]")))

    @staticmethod
    def _archived(db, target_id: str) -> bool:
        return (
            db.execute(
                "SELECT 1 FROM forge_meta WHERE key=?", (f"archived:{owner_key(target_id)}",)
            ).fetchone()
            is not None
        )

    def archive_target(self, target_id: str) -> None:
        with self.connect(write=True) as db:
            return self._archive_target(db, target_id)

    def _archive_target(self, db, target_id):
        if not target_id or safe_text(target_id) != target_id:
            return
        db.execute(
            "INSERT OR IGNORE INTO forge_meta VALUES(?, '1')", (f"archived:{owner_key(target_id)}",)
        )
        aliases = _aliases(target_id)
        db.execute("UPDATE forge_watches SET ignored=1, followup_id='', pending_followup='' WHERE target_id IN (?,?)", aliases)
        db.execute("UPDATE forge_branch_watches SET ignored=1 WHERE target_id IN (?,?)", aliases)
        db.execute(
            """UPDATE forge_events SET status='done', handled_at=?
               WHERE target_id IN (?,?) AND status!='done'""",
            (utc_now(), *aliases),
        )

    def reset_project_watches(self, target_id: str, revision: int, *, archived: bool) -> None:
        """A missed archive and its restore converge in a single transaction."""
        key = "watch_reset:" + owner_key(target_id)
        with self.connect(write=True) as db:
            previous = db.execute("SELECT value FROM forge_meta WHERE key=?", (key,)).fetchone()
            if previous and int(previous[0]) >= revision:
                return  # Retried ACKs must not remove newly added watches.
            self._archive_target(db, target_id)
            if not archived:
                db.execute("DELETE FROM forge_meta WHERE key=?", ("archived:" + owner_key(target_id),))
            db.execute("INSERT OR REPLACE INTO forge_meta VALUES(?,?)", (key, str(revision)))

    def unarchive_target(self, target_id: str) -> None:
        if not target_id or safe_text(target_id) != target_id:
            return
        with self.connect(write=True) as db:
            db.execute("DELETE FROM forge_meta WHERE key=?", (f"archived:{owner_key(target_id)}",))

    def upsert_branch_watch(
        self, target_id: str, forge: str, host: str, repo: str, branch: str, intent: str = "own_pr"
    ) -> bool:
        if (
            not target_id
            or safe_text(target_id) != target_id
            or forge not in ("gitlab", "github")
            or intent not in INTENTS
            or not valid_branch(branch)
            or safe_text(branch) != branch
        ):
            return False
        validate_repo(host, repo)
        with self.connect(write=True) as db:
            if self._archived(db, target_id):
                return False
            db.execute(
                """INSERT INTO forge_branch_watches(forge,host,repo,branch,target_id,intent)
                   VALUES(?,?,?,?,?,?) ON CONFLICT DO UPDATE SET intent=excluded.intent
                   WHERE upgraded_ref_key='' AND ignored=0""",
                (forge, host, repo, branch, target_id, intent),
            )
            return True

    def list_branch_watches(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM forge_branch_watches WHERE ignored=0 AND upgraded_ref_key=''"
                )
            ]

    def promote_branch(self, anchor: dict[str, Any], ref: WorkRef) -> None:
        """Atomically consume a branch without stealing/reviving an explicit watch."""
        now = utc_now()
        with self.connect(write=True) as db:
            cur = db.execute(
                """UPDATE forge_branch_watches SET upgraded_ref_key=?
                   WHERE forge=? AND host=? AND repo=? AND branch=? AND target_id=?
                     AND ignored=0 AND upgraded_ref_key=''""",
                (ref.key, ref.forge, ref.host, ref.repo, anchor["branch"], anchor["target_id"]),
            )
            if cur.rowcount:
                db.execute(
                    """INSERT OR IGNORE INTO forge_watches(
                       ref_key,target_id,forge,host,repo,kind,iid,intent,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ref.key,
                        anchor["target_id"],
                        ref.forge,
                        ref.host,
                        ref.repo,
                        ref.kind,
                        ref.iid,
                        anchor["intent"],
                        now,
                        now,
                    ),
                )

    def upsert_watch(
        self,
        ref: WorkRef,
        target_id: str,
        *,
        snapshot: ItemSnapshot | None = None,
        last_note_id: int = 0,
        last_review_note_id: int = 0,
        last_review_id: int = 0,
        intent: str = "",
        parent_ref_key: str = "",
        auto_discovered: bool = False,
        follow_mode: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        if intent and intent not in INTENTS:
            raise ValueError("无效的订阅意图")
        with self.connect(write=True) as db:
            if self._archived(db, target_id):
                raise ValueError("会话已归档")
            existing = db.execute("SELECT * FROM forge_watches WHERE ref_key=?", (ref.key,)).fetchone()
            if (existing and not existing["ignored"]
                    and owner_key(existing["target_id"]) != owner_key(target_id)):
                raise ValueError("此对象已有其他会话跟进，请先取消原关注")
            if existing and not existing["ignored"] and follow_mode:
                if existing["follow_mode"] != follow_mode or existing["intent"] != intent:
                    raise ValueError("已按其他条件关注，请先确认是否要替换")
                return dict(existing)
            if existing and existing["ignored"] and snapshot:
                db.execute("DELETE FROM forge_watches WHERE ref_key=?", (ref.key,))
                existing = None
            if existing:
                db.execute(
                    """UPDATE forge_watches SET target_id=?, ignored=0, updated_at=?,
                       intent=COALESCE(NULLIF(?, ''), intent) WHERE ref_key=?""",
                    (target_id, now, intent, ref.key),
                )
                row = db.execute("SELECT * FROM forge_watches WHERE ref_key=?", (ref.key,)).fetchone()
                return dict(row)
            db.execute(
                """INSERT INTO forge_watches(
                    ref_key, target_id, forge, host, repo, kind, iid,
                    title, item_created_at, last_updated_at, last_note_id,
                    last_review_note_id, last_head_sha, last_ci_status, last_state, last_unmergeable,
                    project_id, parent_ref_key, auto_discovered, assignees_json, created_at, updated_at,
                    intent, last_review_id, last_notes_count, last_pipeline_id, follow_mode
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ref.key,
                    target_id,
                    ref.forge,
                    ref.host,
                    ref.repo,
                    ref.kind,
                    ref.iid,
                    safe_text(snapshot.title) if snapshot else "",
                    safe_text(snapshot.created_at) if snapshot else "",
                    safe_text(snapshot.updated_at) if snapshot else "",
                    max(0, int(last_note_id)),
                    max(0, int(last_review_note_id)),
                    safe_text(snapshot.head_sha) if snapshot else "",
                    safe_text(snapshot.pipeline_status) if snapshot else "",
                    safe_text(snapshot.state) if snapshot else "",
                    int(bool(snapshot.unmergeable)) if snapshot else 0,
                    snapshot.project_id if snapshot else None,
                    parent_ref_key,
                    int(bool(auto_discovered)),
                    json.dumps([safe_text(a) for a in snapshot.assignees]) if snapshot else "[]",
                    now,
                    now,
                    intent,
                    last_review_id,
                    int(snapshot.user_notes_count) if snapshot else -1,
                    snapshot.pipeline_id if snapshot else "",
                    follow_mode or "",
                ),
            )
            row = db.execute("SELECT * FROM forge_watches WHERE ref_key=?", (ref.key,)).fetchone()
            return dict(row)

    def prepare_followup(self, target, refs, request_id, *, replay_only=False):
        """A retry can recover its original proposal, never resurrect a cancelled binding."""
        refs = sorted(set(refs))
        if not refs or not request_id:
            raise ValueError("缺少关注对象或请求编号。")
        with self.connect(write=True) as db:
            prior = db.execute("SELECT * FROM forge_followups WHERE request_id=?", (request_id,)).fetchone()
            if prior:
                if prior["target_id"] != target or json.loads(prior["refs"]) != refs:
                    raise ValueError("关注请求内容已变更。")
                for ref in refs:
                    if not db.execute("""SELECT 1 FROM forge_watches WHERE ref_key=? AND target_id=?
                            AND ignored=0 AND ? IN (pending_followup, followup_id)""",
                            (ref, target, prior["followup_id"])).fetchone():
                        raise ValueError("关注关系已变更，请重新检查。")
                return prior["followup_id"]
            if replay_only:
                return None
            candidate = uuid4().hex
            db.execute("INSERT INTO forge_followups(request_id,target_id,refs,followup_id) VALUES(?,?,?,?)",
                       (request_id, target, json.dumps(refs), candidate))
            for ref in refs:
                if not db.execute("""UPDATE forge_watches SET pending_followup=?
                        WHERE ref_key=? AND target_id=? AND ignored=0""", (candidate, ref, target)).rowcount:
                    raise ValueError("关注关系已变更，请重新检查。")
            return candidate

    def followup_changes(self):
        # A shared grant remains live until the last corresponding watch is gone.
        with self.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT target_id, request_id, followup_id,
                    (SELECT count(*) FROM forge_watches WHERE pending_followup=f.followup_id
                     AND ignored=0) != json_array_length(refs) AS revoke
                FROM forge_followups f WHERE retired=0 AND NOT EXISTS (
                    SELECT 1 FROM forge_watches w WHERE w.followup_id=f.followup_id AND ignored=0)
            """)]

    def retire_followup(self, candidate):
        with self.connect(write=True) as db:
            db.execute("UPDATE forge_watches SET pending_followup='' WHERE pending_followup=?", (candidate,))
            db.execute("UPDATE forge_followups SET retired=1 WHERE followup_id=?", (candidate,))

    def confirm_followup(self, target, request_id, candidate):
        with self.connect(write=True) as db:
            row = db.execute("""SELECT refs FROM forge_followups
                WHERE target_id=? AND request_id=? AND followup_id=?""", (target, request_id, candidate)).fetchone()
            if not row:
                return False
            refs = json.loads(row[0])
            watches = db.execute("""SELECT followup_id,pending_followup FROM forge_watches
                WHERE ref_key IN (SELECT value FROM json_each(?)) AND target_id=? AND ignored=0""",
                (row[0], target)).fetchall()
            if len(watches) != len(refs):
                return False
            if all(w["followup_id"] == candidate for w in watches):
                return True
            if not all(w["pending_followup"] == candidate for w in watches):
                return False
            db.execute("""UPDATE forge_watches SET followup_id=?, pending_followup=''
                WHERE target_id=? AND pending_followup=? AND ignored=0""", (candidate, target, candidate))
            return True

    def remove_watch(self, ref_key: str, *, target_id: str | None = None) -> bool:
        with self.connect(write=True) as db:
            if target_id is not None:
                cur = db.execute(
                    """UPDATE forge_watches SET ignored=1, followup_id='', pending_followup='', updated_at=?
                       WHERE ref_key=? AND target_id IN (?,?) AND ignored=0""",
                    (utc_now(), ref_key, *_aliases(target_id)),
                )
            else:
                cur = db.execute(
                    """UPDATE forge_watches SET ignored=1, followup_id='', pending_followup='', updated_at=?
                       WHERE ref_key=? AND ignored=0""",
                    (utc_now(), ref_key),
                )
            if cur.rowcount:
                db.execute("""UPDATE forge_events SET status='done',handled_at=?
                           WHERE ref_key=? AND status!='done'""", (utc_now(), ref_key))
            return cur.rowcount > 0

    def list_watches(
        self, *, target_id: str | None = None, include_ignored: bool = False
    ) -> list[dict[str, Any]]:
        where_ignored = "" if include_ignored else "ignored=0"
        with self.connect() as db:
            if target_id is not None:
                clause = "target_id IN (?,?)" + (f" AND {where_ignored}" if where_ignored else "")
                rows = db.execute(
                    f"SELECT * FROM forge_watches WHERE {clause} ORDER BY created_at ASC",
                    _aliases(target_id),
                ).fetchall()
            else:
                clause = f"WHERE {where_ignored}" if where_ignored else ""
                rows = db.execute(
                    f"SELECT * FROM forge_watches {clause} ORDER BY target_id ASC, created_at ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    def find_watch(self, ref_key: str, *, include_ignored: bool = False) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM forge_watches WHERE ref_key=?", (ref_key,)).fetchone()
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
        new_last_review_id: int = 0,
        intent: str = "",
        target_id: str = "",
        notes_complete: bool = True,
        events: list[ForgeEvent],
        discovered_children: tuple[tuple[ItemSnapshot, str], ...] = (),
    ) -> list[ForgeEvent]:
        """Atomically advance cursors, register discovered child MRs, and enqueue new events."""
        now = utc_now()
        assignees = json.dumps([safe_text(a) for a in snapshot.assignees])
        with self.connect(write=True) as db:
            cur = db.execute(
                """UPDATE forge_watches
                   SET title=?, item_created_at=CASE WHEN item_created_at='' THEN ? ELSE item_created_at END,
                       last_updated_at=?, last_note_id=max(last_note_id, ?),
                       last_review_note_id=max(last_review_note_id, ?),
                       last_review_id=max(last_review_id, ?), intent=COALESCE(NULLIF(?, ''), intent),
                       last_notes_count=?,
                       last_head_sha=?, last_ci_status=?, last_pipeline_id=?, last_state=?,
                       last_unmergeable=?, project_id=COALESCE(?, project_id),
                       assignees_json=CASE WHEN ? != '[]' THEN ? ELSE assignees_json END,
                       updated_at=?
                   WHERE ref_key=? AND ignored=0 AND (?='' OR target_id=?)""",
                (
                    safe_text(snapshot.title),
                    safe_text(snapshot.created_at),
                    safe_text(snapshot.updated_at) if notes_complete else "",
                    int(new_last_note_id),
                    int(new_last_review_note_id),
                    int(new_last_review_id),
                    intent,
                    int(snapshot.user_notes_count) if notes_complete else -1,
                    safe_text(snapshot.head_sha),
                    safe_text(snapshot.pipeline_status),
                    snapshot.pipeline_id,
                    safe_text(snapshot.state),
                    int(bool(snapshot.unmergeable)),
                    snapshot.project_id,
                    assignees,
                    assignees,
                    now,
                    ref_key,
                    target_id,
                    target_id,
                ),
            )
            if not cur.rowcount:
                return []
            for child_snap, child_intent in discovered_children:
                child_ref = child_snap.ref
                # No notes fetched yet: never seed updated_at or terminal state here.
                db.execute(
                    """INSERT OR IGNORE INTO forge_watches(
                        ref_key, target_id, forge, host, repo, kind, iid,
                        title, item_created_at, intent,
                        project_id, parent_ref_key, auto_discovered, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        child_ref.key,
                        target_id,
                        child_ref.forge,
                        child_ref.host,
                        child_ref.repo,
                        child_ref.kind,
                        child_ref.iid,
                        safe_text(child_snap.title),
                        safe_text(child_snap.created_at),
                        child_intent,
                        child_snap.project_id,
                        ref_key,
                        1,
                        now,
                        now,
                    ),
                )
            return self._enqueue(db, events, intent)

    def enqueue_events(self, events: list[ForgeEvent]) -> list[ForgeEvent]:
        if not events:
            return []
        with self.connect(write=True) as db:
            return self._enqueue(db, events)

    def _enqueue(self, db, events: list[ForgeEvent], intent: str = "") -> list[ForgeEvent]:
        inserted = []
        for event in events:
            if event.target_id and self._archived(db, event.target_id):
                continue
            payload = {k: safe_text(v) if isinstance(v, str) else v for k, v in event.payload.items()}
            payload.pop("followup_id", None)
            if event.target_id.startswith("project:"):
                watch = db.execute(
                    "SELECT followup_id FROM forge_watches WHERE ref_key=? AND target_id=? AND ignored=0",
                    (event.ref.key, event.target_id),
                ).fetchone()
                if watch and watch[0]:
                    payload["followup_id"] = watch[0]
            if intent:
                payload["intent"] = intent
            cur = db.execute(
                """INSERT OR IGNORE INTO forge_events(
                    event_key, target_id, ref_key, kind, summary, payload_json, created_at
                ) VALUES(?,?,?,?,?,?,?)""",
                (
                    safe_text(event.event_key),
                    event.target_id,
                    event.ref.key,
                    event.kind,
                    safe_text(event.summary),
                    json.dumps(payload, ensure_ascii=False),
                    safe_text(event.created_at) or utc_now(),
                ),
            )
            if cur.rowcount:
                inserted.append(event)
        return inserted

    def legacy_batch_cards(self):
        with self.connect() as db:
            return [row[0].removeprefix("card_rev:") for row in db.execute(
                "SELECT key FROM forge_meta WHERE key GLOB 'card_rev:batch:*'"
            )]

    def unassigned_events(self):
        with self.connect() as db:
            rows = db.execute("""SELECT * FROM forge_events WHERE target_id='' AND status!='done'
                                 ORDER BY created_at, rowid""")
            return [dict(row, payload=json.loads(row["payload_json"])) for row in rows]

    def reassign_events(self, event_keys: list[str], target_id: str) -> int:
        if not target_id:
            return 0
        with self.connect(write=True) as db:
            if self._archived(db, target_id):
                return 0
            return db.executemany("""UPDATE forge_events SET target_id=?, status='pending',
                delivered_at=NULL, attempts=0 WHERE event_key=? AND target_id='' AND status!='done'
                AND NOT EXISTS (SELECT 1 FROM forge_watches w WHERE w.ref_key=forge_events.ref_key
                    AND ignored=0 AND target_id!=?)""", [(target_id, k, target_id) for k in event_keys]).rowcount

    def _return_to_inbox(self, db, keys, target_id):
        """Detach only objects in this project's failed delivery, ignoring stale receipts."""
        if not target_id or not owner_key(target_id).startswith("project:"):
            return 0
        aliases = _aliases(target_id)
        refs = db.execute("""SELECT DISTINCT ref_key FROM forge_events
            WHERE target_id IN (?,?) AND status!='done'
            AND event_key IN (SELECT value FROM json_each(?))""",
            (*aliases, json.dumps(keys))).fetchall()
        # An ignored watch suppresses future mentions. Remove the invalid binding instead.
        params = [(row[0], *aliases) for row in refs]
        db.executemany("DELETE FROM forge_watches WHERE ref_key=? AND target_id IN (?,?) AND ignored=0", params)
        return db.executemany("""UPDATE forge_events SET target_id='', status='pending',
            delivered_at=NULL, attempts=0 WHERE ref_key=? AND target_id IN (?,?) AND status!='done'""",
            params).rowcount

    def reconcile_inbox(self):
        # A manual follow or a restart between binding and delivery wins over old cards.
        with self.connect(write=True) as db:
            db.execute("""UPDATE forge_events AS e SET target_id=w.target_id, status='pending',
                attempts=0, delivered_at=NULL FROM forge_watches AS w
                WHERE e.target_id='' AND e.status!='done' AND e.ref_key=w.ref_key
                AND w.ignored=0 AND w.intent!='dependency'
                AND (w.last_state NOT IN ('closed','merged') OR e.created_at>=w.last_updated_at)""")

    def dismiss_unassigned(self, keys):
        with self.connect(write=True) as db:
            db.executemany("""UPDATE forge_events SET status='done', handled_at=?
                WHERE event_key=? AND target_id='' AND status!='done'""", [(utc_now(), k) for k in keys])

    def pending_events(
        self,
        *,
        target_id: str | None = None,
        max_attempts: int = 2,
        redeliver_after_sec: int = 600,
    ) -> list[dict[str, Any]]:
        stale_cutoff = (datetime.now(UTC) - timedelta(seconds=max(0, redeliver_after_sec))).isoformat()
        ready_clause = "(status='pending' OR (status='delivered' AND COALESCE(delivered_at, '') <= ?))"
        with self.connect() as db:
            if target_id is not None:
                rows = db.execute(
                    f"""SELECT * FROM forge_events
                        WHERE {ready_clause}
                          AND target_id IN (?,?) AND attempts < ?
                        ORDER BY created_at ASC""",
                    (stale_cutoff, *_aliases(target_id), max_attempts),
                ).fetchall()
            else:
                rows = db.execute(
                    f"""SELECT * FROM forge_events
                        WHERE {ready_clause}
                          AND attempts < ?
                        ORDER BY target_id ASC, created_at ASC, rowid ASC""",
                    (stale_cutoff, max_attempts),
                ).fetchall()
            return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]

    def has_active_delivery(self, target_id: str, *, cooldown_sec: int = 600) -> bool:
        """True when a batch is still in flight on target_id within the cooldown window."""
        if not target_id or cooldown_sec <= 0:
            return False
        cutoff = (datetime.now(UTC) - timedelta(seconds=cooldown_sec)).isoformat()
        with self.connect() as db:
            row = db.execute(
                """SELECT 1 FROM forge_events
                   WHERE target_id IN (?,?) AND status='delivered'
                     AND COALESCE(delivered_at, '') > ?
                   LIMIT 1""",
                (*_aliases(target_id), cutoff),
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
                   WHERE target_id IN (?,?) AND COALESCE(delivered_at, '') > ?
                   LIMIT 1""",
                (*_aliases(target_id), cutoff),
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

    def mark_delivered(self, event_keys: list[str], *, target_id=None, delivery_id="") -> int:
        if not event_keys:
            return 0
        now = utc_now()
        with self.connect(write=True) as db:
            cur = db.executemany(
                """UPDATE forge_events
                   SET status='delivered', attempts=attempts+1, delivered_at=?, delivery_id=?
                   WHERE event_key=? AND status!='done' AND (? IS NULL OR target_id IN (?,?))""",
                [(now, delivery_id, key, target_id, *_aliases(target_id or "")) for key in event_keys],
            )
            if delivery_id and cur.rowcount != len(event_keys):
                db.rollback()
                return 0
            return cur.rowcount

    def settle_delivery(self, target, keys, delivery_id, status):
        """Validate and settle in one transaction, including retries after a manual reset."""
        if not delivery_id or not isinstance(delivery_id, str) or not keys:
            return False
        with self.connect(write=True) as db:
            rows = db.execute("""SELECT event_key FROM forge_events WHERE target_id IN (?,?)
                AND status='delivered' AND delivery_id=?""", (*_aliases(target), delivery_id))
            if {r[0] for r in rows} != set(keys):
                return False
            if status == "archived":
                self._archive_target(db, target)
            elif status == "missing":
                return self._return_to_inbox(db, keys, target)
            elif status in ("accepted", "done"):
                return self._mark_done(db, keys, target, True)
            elif status in ("unavailable", "failed", "split"):
                db.execute("""UPDATE forge_events SET status='pending', delivered_at=NULL,
                    attempts=attempts-?, delivery_id='' WHERE delivery_id=? AND status='delivered'
                    AND target_id IN (?,?)""", (int(status == "split"), delivery_id, *_aliases(target)))
                return False
            else:
                return False
            return True

    def mark_done(self, event_keys: list[str], *, target_id: str | None = None, accepted=False) -> int:
        with self.connect(write=True) as db:
            return self._mark_done(db, event_keys, target_id, accepted)

    def _mark_done(self, db, event_keys, target_id, accepted):
        if not event_keys:
            return 0
        now = utc_now()
        placeholders = ",".join("?" for _ in event_keys)
        if target_id:
            event_keys = [row[0] for row in db.execute(
                f"SELECT event_key FROM forge_events WHERE event_key IN ({placeholders}) AND target_id IN (?,?)",
                (*event_keys, *_aliases(target_id)),
            )]
            if not event_keys:
                return 0
            placeholders = ",".join("?" for _ in event_keys)
        # Retire only the specific watches acknowledged by project storage.
        # A replay of an old receipt must never consume a new subscription.
        if accepted and target_id:
            db.execute("DELETE FROM forge_meta WHERE key=?", ("failed:" + target_id,))
            # A queued one-shot turn still needs the grant even after its watch is retired.
            db.execute(f"""UPDATE forge_followups SET retired=1 WHERE followup_id IN (
                SELECT followup_id FROM forge_watches WHERE follow_mode='once' AND target_id IN (?,?)
                AND ref_key IN (SELECT ref_key FROM forge_events WHERE event_key IN ({placeholders})))""",
                (*_aliases(target_id), *event_keys))
            db.execute(f"""UPDATE forge_watches SET ignored=1, followup_id='', pending_followup='', updated_at=?
                WHERE follow_mode='once' AND ignored=0 AND target_id IN (?,?)
                AND ref_key IN (SELECT ref_key FROM forge_events
                    WHERE event_key IN ({placeholders}) AND status!='done')""",
                (now, *_aliases(target_id), *event_keys))
            db.execute("""UPDATE forge_events SET status='done', handled_at=?
                WHERE target_id IN (?,?) AND status!='done' AND ref_key IN
                (SELECT ref_key FROM forge_watches WHERE ignored=1 AND follow_mode='once'
                 AND target_id IN (?,?))""", (now, *_aliases(target_id), *_aliases(target_id)))
        rows = db.execute(
            f"SELECT target_id, payload_json FROM forge_events WHERE event_key IN ({placeholders})",
            tuple(event_keys),
        ).fetchall()
        by_owner: dict[str, set[str]] = {}
        for row in rows:
            tid = str(row["target_id"] or "").strip()
            if not tid or self._archived(db, tid):
                continue
            try:
                intent = str(json.loads(row["payload_json"]).get("intent") or "")
            except (TypeError, ValueError):
                intent = ""
            if intent in INTENTS:
                by_owner.setdefault(owner_key(tid), set()).add(intent)
        for owner, intents in by_owner.items():
            key = f"woke_intents:{owner}"
            existing = db.execute("SELECT value FROM forge_meta WHERE key=?", (key,)).fetchone()
            seen = set(json.loads(existing[0])) if existing else set()
            db.execute(
                """INSERT INTO forge_meta VALUES(?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (key, json.dumps(sorted(seen.union(intents)))),
            )
        cur = db.executemany(
            """UPDATE forge_events
               SET status='done', handled_at=?
               WHERE event_key=?""",
            [(now, key) for key in event_keys],
        )
        return cur.rowcount

    def exhausted_events(self, *, max_attempts: int = 2, redeliver_after_sec: int = 600) -> list[dict[str, Any]]:
        """The last attempt still has the full acknowledgement window."""
        cutoff = (datetime.now(UTC) - timedelta(seconds=max(0, redeliver_after_sec))).isoformat()
        with self.connect() as db:
            rows = db.execute(
                """SELECT * FROM forge_events
                   WHERE target_id!='' AND attempts >= ?
                   AND (status='pending' OR (status='delivered' AND COALESCE(delivered_at,'') <= ?))
                   ORDER BY created_at ASC""",
                (max_attempts, cutoff),
            ).fetchall()
            return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]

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
            watches = db.execute("SELECT COUNT(*) FROM forge_watches WHERE ignored=0").fetchone()[0]
            pending = db.execute("SELECT COUNT(*) FROM forge_events WHERE status!='done'").fetchone()[0]
            unassigned = db.execute(
                "SELECT COUNT(*) FROM forge_events WHERE status!='done' AND target_id=''"
            ).fetchone()[0]
            return dict(watches=watches, pending=pending, unassigned=unassigned)
