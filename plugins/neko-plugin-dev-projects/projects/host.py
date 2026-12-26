"""Each loaded package has its own module namespace and host ports."""

import asyncio
import sqlite3
from contextlib import closing, contextmanager

from neko_plugin_sdk import PluginContext

from .schema import ensure_schema

ctx: PluginContext
loop: asyncio.AbstractEventLoop


def initialize(context):
    global ctx
    ctx = context
    root = ctx.data_dir
    if root.parent.is_symlink() or root.is_symlink() or (root / "projects.sqlite3").is_symlink():
        raise ValueError("数据库路径禁止符号链接")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    legacy = None
    if ctx.config.get("import_legacy_database"):
        candidate = root.parent / "dev-projects" / "projects.sqlite3"
        if candidate.parent.is_symlink() or candidate.is_symlink():
            raise ValueError("旧版数据库路径禁止符号链接")
        if candidate.is_file():
            legacy = candidate
    with database(legacy) as db:
        ensure_schema(db)
        # A previous gateway may have stopped mid-stream. Never replay its input.
        db.execute("UPDATE desktop_turns SET status='failed' WHERE status='inProgress'")
        if legacy is None or db.execute("SELECT 1 FROM projects LIMIT 1").fetchone():
            return
        tables = {
            r[0]
            for r in db.execute(
                "SELECT name FROM legacy.sqlite_master WHERE type='table'"
            )
        }
        for table in ("projects", "project_messages", "project_tombstones"):
            if table not in tables:
                continue
            source = {r[1] for r in db.execute(f"PRAGMA legacy.table_info({table})")}
            columns = ",".join(
                r[1]
                for r in db.execute(f"PRAGMA main.table_info({table})")
                if r[1] in source
            )
            db.execute(
                f"INSERT INTO main.{table}({columns}) SELECT {columns} FROM legacy.{table}"
            )


@contextmanager
def database(legacy=None):
    with (
        closing(sqlite3.connect(ctx.data_dir / "projects.sqlite3", timeout=15, uri=True)) as db,
        db,
    ):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if legacy is not None:
            db.execute("ATTACH DATABASE ? AS legacy", (legacy.as_uri() + "?mode=ro",))
            db.execute("BEGIN IMMEDIATE")
        yield db
