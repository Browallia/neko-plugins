"""Bounded local lookup. Only short display hints and identifiers leave this plugin."""

import json
import re
import sqlite3
import time
from pathlib import Path

from fastapi import HTTPException

from neko_plugin_sdk import redact_secrets

from . import codex_history, host, store


def hint(text):
    text = redact_secrets(" ".join((text or "").split()))
    text = re.sub(r"(?i)\b(?:token|password|api[_-]?key)\s*[:=]\s*\S+|\bsk-[\w-]{16,}", "（已隐藏）", text)
    return re.sub(r"(?:https?://|(?:[A-Za-z]:)?[/\\])\S+", "", text).strip()[:48]


def threads(sid=None):
    try:
        with codex_history._database(host.ctx.runtime.codex_history_home(), "state_5.sqlite") as db:
            db.row_factory = sqlite3.Row
            fields = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            cols = ["id", "cwd"] + [
                f"substr({k},1,4096) AS {k}"
                for k in ("title", "name", "first_user_message", "preview", "git_origin_url", "git_branch")
                if k in fields
            ]
            stamp = "updated_at_ms" if "updated_at_ms" in fields else "updated_at"
            cutoff = int(time.time() - 14 * 86400) * (1000 if stamp.endswith("_ms") else 1)
            condition = "id=?" if sid else f"{stamp}>=? ORDER BY {stamp} DESC"
            rows = db.execute(
                f"""SELECT {",".join(cols)} FROM threads WHERE archived=0
                AND source IN ('cli','vscode','{{"custom":"atlas"}}','{{"custom":"chatgpt"}}')
                AND cwd NOT LIKE '%/squads-v2/%' AND cwd NOT LIKE '%/.myagent/%'
                AND {condition} LIMIT 100""",
                (sid or cutoff,),
            )
            result = []
            for row in rows:
                try:
                    codex_history.identifier(row["id"])
                except HTTPException:
                    continue
                if row["cwd"] and not {".myagent", "squads-v2"}.intersection(Path(row["cwd"]).parts):
                    result.append(dict(row))
            return result
    except (HTTPException, sqlite3.Error, OSError, RuntimeError):
        return []


def same_origin(row, ref):
    origin = (row.get("git_origin_url") or "").rstrip("/").removesuffix(".git")
    match = re.fullmatch(r"(?:(?:https?|ssh)://)?(?:[^/@]*@)?([\w.-]+(?::\d+)?)[/:](.+)", origin)
    return bool(match and match[1].lower() == ref["host"] and match[2] == ref["repo"])


def matches(row, ref):
    text = " ".join(row.get(k) or "" for k in ("title", "name", "first_user_message", "preview"))
    url = re.escape(ref["web_url"].split("://", 1)[-1])
    if re.search(r"https?://" + url + r"(?![\w-])", text):
        return True
    if same_origin(row, ref) and ref.get("branch") and ref["branch"] == row.get("git_branch"):
        return True
    if row.get("git_origin_url") and not same_origin(row, ref):
        return False
    return bool(
        re.search(
            r"(?<![\w./-])(?:"
            + re.escape(ref["repo"].rsplit("/", 1)[0])
            + r"/)?"
            + re.escape(ref["tag"])
            + r"(?![\w-])",
            text,
        )
    )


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
    local = threads()
    active = projects()
    result = {}
    for ref in refs[:5]:
        candidate = next((r for r in local if matches(r, ref)), None)
        dirs = {r["cwd"] for r in local if same_origin(r, ref)}
        parents = set(re.findall(r"(?<![\w/])#(\d+)\b", ref["title"]))
        ranked = []
        for project, watches in active:
            items = watches if isinstance(watches, list) else watches.get("items", [])
            related = [w for w in items if w.get("host") == ref["host"] and w.get("repo") == ref["repo"]]
            if related or dirs.intersection(project["workdirs"]):
                parent = any(w.get("kind") == "issue" and str(w.get("iid")) in parents for w in related)
                ranked.append((parent, dict(id=project["id"], title=hint(project["title"]))))
        ranked.sort(key=lambda item: item[0], reverse=True)
        info = dict(projects=[p for _, p in ranked[:2]])
        if candidate:
            info["thread"] = dict(
                id=candidate["id"], title=hint(candidate.get("name") or candidate.get("title"))
            )
        result[ref["key"]] = info
    return result


def workdirs(ref):
    for row in threads():
        if same_origin(row, ref):
            try:
                return store.directories([row["cwd"]])
            except HTTPException:
                continue
    return []
