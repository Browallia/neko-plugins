"""Each loaded plugin has a private module namespace and database."""

import sqlite3
from contextlib import closing, contextmanager

from neko_plugin_sdk import PluginContext

ctx: PluginContext
DATABASE = "projects-v2.sqlite3"


def supports(name):
    return bool(getattr(ctx.runtime, name, False))


def resumable(provider):
    check = getattr(ctx.runtime, "supports_owner_resume", None)
    return check(provider) if check else provider == "codex"


def resume_failed(result):
    # Only the original SDK lacks the typed failure.
    if supports("supports_owner_resume"):
        return (result.meta or {}).get("session_unavailable")
    return "无法安全续接" in result.error


@contextmanager
def database(write=False):
    path = ctx.data_dir / DATABASE
    if path.parent.parent.is_symlink() or path.parent.is_symlink() or path.is_symlink():
        raise ValueError("数据库路径禁止符号链接")
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


def initialize(context):
    global ctx
    ctx = context
    if ctx.data_dir.parent.is_symlink() or ctx.data_dir.is_symlink():
        raise ValueError("数据库路径禁止符号链接")
    ctx.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with database() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, create_id TEXT NOT NULL UNIQUE,
                fingerprint TEXT NOT NULL, revision INTEGER NOT NULL,
                status TEXT NOT NULL, content TEXT NOT NULL, updated_at TEXT NOT NULL,
                watches TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS project_owner_routes (
                project_id TEXT PRIMARY KEY REFERENCES projects(id),
                provider TEXT, model TEXT, revision INTEGER NOT NULL, updated_at TEXT NOT NULL,
                CHECK ((provider IS NULL) = (model IS NULL))
            );
            CREATE TABLE IF NOT EXISTS project_threads (
                project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
                route TEXT NOT NULL, thread_id TEXT UNIQUE NOT NULL
            );
            CREATE TABLE IF NOT EXISTS project_follows (
                project_id TEXT PRIMARY KEY REFERENCES projects(id), muted INTEGER NOT NULL,
                after_revision INTEGER NOT NULL, wait_ref TEXT
            );
            CREATE TABLE IF NOT EXISTS project_announcements (
                project_id TEXT NOT NULL REFERENCES projects(id), revision INTEGER NOT NULL,
                kind TEXT NOT NULL, summary TEXT NOT NULL,
                PRIMARY KEY(project_id, revision)
            );
            CREATE TABLE IF NOT EXISTS project_messages (
                id INTEGER PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
                request_id TEXT NOT NULL, source TEXT NOT NULL, role TEXT NOT NULL,
                text TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                forge TEXT, batch_id TEXT,
                UNIQUE(project_id, request_id, role)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS project_inbox
                ON project_messages(project_id, request_id) WHERE role != 'assistant';
            CREATE INDEX IF NOT EXISTS project_feed ON project_messages(project_id, id);
            CREATE INDEX IF NOT EXISTS project_batch ON project_messages(project_id, batch_id);
            CREATE TABLE IF NOT EXISTS desktop_threads (
                id TEXT PRIMARY KEY, model TEXT NOT NULL, cwd TEXT NOT NULL,
                preview TEXT NOT NULL DEFAULT '', session_id TEXT,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS desktop_turns (
                id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES desktop_threads(id),
                prompt TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '', status TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS desktop_history ON desktop_turns(thread_id);
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(projects)")}
        if "watch_reset" not in columns:
            db.execute("ALTER TABLE projects ADD COLUMN watch_reset INTEGER")
        if "turn_epoch" not in columns:
            db.execute("ALTER TABLE projects ADD COLUMN turn_epoch INTEGER NOT NULL DEFAULT 0")
        db.execute("""CREATE TABLE IF NOT EXISTS project_committed_receipts(
            project_id TEXT NOT NULL REFERENCES projects(id), subtask_id INTEGER NOT NULL, attempt INTEGER NOT NULL,
            PRIMARY KEY(project_id, subtask_id, attempt))""")
        for column in ("task_snapshot", "receipt_key"):
            if column not in {row["name"] for row in db.execute("PRAGMA table_info(project_messages)")}:
                db.execute(f"ALTER TABLE project_messages ADD COLUMN {column} TEXT")
        if "effort" not in {row["name"] for row in db.execute("PRAGMA table_info(project_owner_routes)")}:
            db.execute("ALTER TABLE project_owner_routes ADD COLUMN effort TEXT")
        if "materials_hash" not in {row["name"] for row in db.execute("PRAGMA table_info(project_threads)")}:
            db.execute("ALTER TABLE project_threads ADD COLUMN materials_hash TEXT")
        if "owner_route" not in {row["name"] for row in db.execute("PRAGMA table_info(project_messages)")}:
            db.execute("ALTER TABLE project_messages ADD COLUMN owner_route TEXT")
        db.execute("UPDATE desktop_turns SET status='failed' WHERE status='inProgress'")
