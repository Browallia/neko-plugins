"""Each loaded package has its own module namespace and host ports."""

import sqlite3
from contextlib import closing, contextmanager

from backend.plugins.sdk import PluginContext

from .schema import ensure_schema

ctx: PluginContext


def initialize(context):
    global ctx
    ctx = context
    root = ctx.data_dir
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    prev_plugin = root.parent / "dev-projects" / "projects.sqlite3"
    main = root.parents[1] / "agent.sqlite3"
    if (
        main.is_symlink()
        or prev_plugin.is_symlink()
        or (root / "projects.sqlite3").is_symlink()
    ):
        raise ValueError("数据库路径禁止符号链接")
    legacy_source = prev_plugin if prev_plugin.is_file() else main
    drop_legacy = legacy_source == main
    with database(legacy_source) as db:
        ensure_schema(db)
        if db.execute("SELECT 1 FROM projects LIMIT 1").fetchone():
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
        if drop_legacy:
            for table in ("project_messages", "project_tombstones", "projects"):
                db.execute(f"DROP TABLE IF EXISTS legacy.{table}")


@contextmanager
def database(legacy=None):
    with (
        closing(sqlite3.connect(ctx.data_dir / "projects.sqlite3", timeout=15)) as db,
        db,
    ):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if legacy is not None:
            db.execute("ATTACH DATABASE ? AS legacy", (str(legacy),))
            db.execute("BEGIN IMMEDIATE")
        yield db
