"""Project aggregates and their durable turn inbox in the plugin database."""


def ensure_schema(db):
    # Never executescript here: callers can already own a write transaction.
    db.execute("""CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE COLLATE NOCASE,
        document TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS project_tombstones (
        id TEXT PRIMARY KEY, source_revision INTEGER NOT NULL, deleted_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS project_messages (
        id INTEGER PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        slot_id TEXT NOT NULL, request_id TEXT NOT NULL COLLATE NOCASE,
        role TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL,
        mode TEXT NOT NULL, created_at TEXT NOT NULL,
        activities TEXT NOT NULL DEFAULT '[]',
        UNIQUE (project_id, slot_id, request_id, role)
    )""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(project_messages)")}
    for name, kind in (
        ("reply_to", "INTEGER"),
        ("quoted_role", "TEXT"),
        ("quoted_text", "TEXT"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE project_messages ADD COLUMN {name} {kind}")
    db.execute("""CREATE INDEX IF NOT EXISTS project_feed
                  ON project_messages (project_id, slot_id, id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS desktop_threads (
        id TEXT PRIMARY KEY, model TEXT NOT NULL, cwd TEXT NOT NULL,
        preview TEXT NOT NULL DEFAULT '', session_id TEXT,
        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS desktop_turns (
        id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES desktop_threads(id),
        prompt TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '', status TEXT NOT NULL
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS desktop_history ON desktop_turns(thread_id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS external_watches (
        project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
        watches_json TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL
    )""")
