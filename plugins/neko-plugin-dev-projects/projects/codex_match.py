"""Bounded local lookup. Only short display hints and identifiers leave this plugin."""

import json
import re
import sqlite3
from pathlib import Path

from fastapi import HTTPException

from neko_plugin_sdk import redact_secrets

from . import codex_history, host, store


def hint(text):
    text = redact_secrets(" ".join((text or "").split()))
    text = re.sub(r"(?i)\b(?:token|password|api[_-]?key)\s*[:=]\s*\S+|\bsk-[\w-]{16,}", "（已隐藏）", text)
    return re.sub(r"(?:https?://|(?:[A-Za-z]:)?[/\\])\S+", "", text).strip()[:48]


def eligible_thread(sid):
    sid = codex_history.identifier(sid)
    try:
        with codex_history._database(host.ctx.runtime.codex_history_home(), "state_5.sqlite") as db:
            row = db.execute(
                """SELECT cwd FROM threads WHERE id=? AND archived=0
                AND source IN ('cli','vscode','{"custom":"atlas"}','{"custom":"chatgpt"}')""",
                (sid,),
            ).fetchone()
            return bool(row and row[0] and not {".myagent", "squads-v2"}.intersection(Path(row[0]).parts))
    except (HTTPException, sqlite3.Error, OSError, RuntimeError):
        return False


def projects():
    with host.database() as db:
        return [
            (store.snapshot(row), json.loads(row["watches"]))
            for row in db.execute("SELECT * FROM projects WHERE status!='archived' ORDER BY updated_at DESC")
        ]


def goal_matches(refs):
    """A project goal naming this exact URL is stronger than repository similarity."""
    active = projects()
    result = {}
    for ref in refs[:12]:
        url = ref.get("web_url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        link = re.compile(r"(?<![\w/])" + re.escape(url) + r"(?=$|[\s?#)\]，。；、])")
        ids = [project["id"] for project, _ in active
               if project["status"] != "paused" and link.search(project["goal"])]
        if len(ids) == 1:
            result[ref["key"]] = {"goal_project": ids[0]}
    return result


def suggest(refs):
    active = projects()
    result = {}
    for ref in refs[:5]:
        parents = set(re.findall(r"(?<![\w/])#(\d+)\b", ref["title"]))
        ranked = []
        for project, watches in active:
            items = watches if isinstance(watches, list) else watches.get("items", [])
            related = [w for w in items if w.get("host") == ref["host"] and w.get("repo") == ref["repo"]]
            if related:
                parent = any(w.get("kind") == "issue" and str(w.get("iid")) in parents for w in related)
                ranked.append((parent, dict(id=project["id"], title=hint(project["title"]))))
        ranked.sort(key=lambda item: item[0], reverse=True)
        result[ref["key"]] = dict(projects=[p for _, p in ranked[:2]])
    return result
