"""Forge owns watches and retries. Keep only its latest projection and inbox receipts."""

import asyncio
import contextvars
import json
import re
import sqlite3
import subprocess
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException

from neko_plugin_sdk import redact_secret_fields, redact_secrets

from . import desktop_bridge, host, store

_threads = {}
_ISSUE = re.compile(r"https?://[^\s<>()\[\]\"'`]+/(?:-/)?issues/\d+")


def set_watches(pid, items, removed=None, info=None):
    data = redact_secret_fields([w for w in items[:50] if isinstance(w, dict)])
    info = info or {}
    projection = {"items": data, "total": max(len(data), int(info.get("total") or 0)),
                  "automatic": info.get("automatic"), "interval": info.get("interval")}
    with host.database(True) as db:
        # An explicit unwatch also revokes input already accepted while paused.
        # A truncated projection alone is never evidence of cancellation.
        if removed:
            rows = db.execute("""SELECT id,forge FROM project_messages WHERE project_id=?
                AND source='forge' AND status='queued' AND forge IS NOT NULL""", (pid,)).fetchall()
            for row in rows:
                receipt = json.loads(row["forge"])
                changes = receipt.get("changes", [])
                kept = [c for c in changes if c["ref"] not in removed]
                if len(kept) == len(changes):
                    continue
                # Keep all original event keys to suppress outbox retries.
                receipt["changes"] = kept
                text = "Git 新动态\n" + "\n".join(f'{c["ref"]} · {c["text"]}' for c in kept)
                db.execute("UPDATE project_messages SET text=?,forge=?,status=? WHERE id=?",
                           (text if kept else "已取消关注", store.encode(receipt),
                            "queued" if kept else "archived", row["id"]))
        db.execute(
            "UPDATE projects SET watches=? WHERE id=?", (store.encode(projection), pid)
        )


def projection(row):
    data = json.loads(row["watches"])
    return {"items": data, "total": len(data)} if isinstance(data, list) else data


def watches(pid):
    with host.database() as db:
        return projection(store.load(db, pid))["items"]


def auto_watch(pid, answer):
    urls = list(dict.fromkeys(_ISSUE.findall(answer)))[:10]
    if urls:
        host.ctx.emit_domain_event(
            "dev_projects.watch_requested",
            {"target_id": "project:" + pid, "mode": "auto", "urls": urls},
        )


def branch_coordinates(workspace):
    """Report only a live, host-bound feature worktree; never send Git credentials."""
    branch = workspace.get("branch")
    if not branch or branch.lower() in {"main", "master", "develop", "head"}:
        return None
    if branch.startswith("release/") or redact_secrets(branch) != branch:
        return None
    repo, tree = Path(workspace["repo"]), Path(workspace["path"])
    if not (repo.is_absolute() and tree.is_absolute() and (tree / ".git").is_file()):
        return None

    def git(path, *args):
        return subprocess.check_output(
            ["git", "-C", str(path), *args],
            timeout=3,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()

    common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if (
        git(tree, *common) != git(repo, *common)
        or git(tree, "symbolic-ref", "--short", "HEAD") != branch
    ):
        return None
    origin = git(repo, "remote", "get-url", "origin")
    match = re.fullmatch(
        r"(?:(?:https?|ssh)://(?:[^/?#\s]*@)?([\w.-]+)(?::\d+)?/|(?:[\w.-]+@)?([\w.-]+):)"
        r"([\w.-]+(?:/[\w.-]+)+)/?(?:[?#]\S*)?",
        origin,
    )
    if not match:
        return None
    hostname = (match[1] or match[2]).lower()
    name = match[3].removesuffix(".git")
    if any(part in ("", ".", "..") for part in name.split("/")):
        return None
    if redact_secrets(name) != name or redact_secrets(hostname) != hostname:
        return None
    forge = "github" if "github" in hostname.split(".") else "gitlab"
    return dict(forge=forge, host=hostname, repo=name, branch=branch)


async def watch_branches(pid, items):
    ids = {item.id for item in items}
    for task in await asyncio.to_thread(store.tasks, pid):
        if task["id"] not in ids or not task.get("workspace"):
            continue
        try:
            coordinates = await asyncio.to_thread(branch_coordinates, task["workspace"])
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            continue
        if coordinates:
            host.ctx.emit_domain_event(
                "dev_projects.branch_watch_requested",
                dict(target_id="project:" + pid, intent="own_pr", **coordinates),
            )


def settle(receipt, status):
    # This is a terminal receipt, not a recursive invocation of the source hook.
    contextvars.Context().run(
        host.ctx.emit_domain_event,
        "dev_projects.delivery_settled",
        dict(receipt, status=status),
    )


def thread_batch(thread, batch_id, receipt, message):
    async def drain():
        try:
            while pending:
                key = next(iter(pending))
                ack, text = pending[key]
                try:
                    cwd = await asyncio.to_thread(
                        desktop_bridge.native_thread_cwd, thread
                    )
                    status = (
                        "archived"
                        if cwd is None
                        else await desktop_bridge.send_thread_turn(thread, text, cwd)
                    )
                except Exception:
                    status = "failed"
                del pending[key]
                settle(ack, status)
        finally:
            _threads.pop(thread, None)

    if thread in _threads:
        _threads[thread][1].setdefault(batch_id, (receipt, message))
    else:
        pending = {batch_id: (receipt, message)}
        _threads[thread] = (
            asyncio.create_task(drain(), context=contextvars.Context()),
            pending,
        )


async def close():
    workers = [worker for worker, _ in _threads.values()]
    for worker in workers:
        worker.cancel()
    await asyncio.gather(*workers, return_exceptions=True)


async def batch(data, send):
    target = str(data.get("target_id") or "").strip()
    text = str(data.get("message") or "").strip()
    keys = [k for k in data.get("event_keys") or [] if isinstance(k, str) and k]
    if not target or not keys or not text:
        return
    attempt = data.get("attempt")
    suffix = f":a{attempt}" if isinstance(attempt, int) and attempt > 1 else ""
    seed = f"forge:{target}:" + ",".join(sorted(keys))
    batch_id = str(uuid5(NAMESPACE_URL, seed))
    rid = str(uuid5(NAMESPACE_URL, seed + suffix))
    receipt = dict(request_id=rid, target_id=target, event_keys=keys)
    if target.startswith("thread:"):
        thread_batch(target.removeprefix("thread:"), batch_id, receipt, text)
        return
    pid = target.removeprefix("project:")
    if not pid or ":" in pid:
        return
    changes = data.get("changes")
    if changes is not None and (
        not isinstance(changes, list) or len(changes) != len(keys)
        or not all(isinstance(item, dict) and isinstance(item.get("ref"), str)
                   and isinstance(item.get("text"), str) for item in changes)
    ):
        return
    if changes:
        changes = [{"ref": redact_secrets(c["ref"])[:500], "text": redact_secrets(c["text"])[:300],
                    "kind": str(c.get("kind") or "")[:32]} for c in changes]
    try:
        await send(pid, rid, "forge", text, forge=receipt, batch_id=batch_id, changes=changes)
    except HTTPException as exc:
        status = "archived" if exc.status_code == 404 or exc.detail == "项目已归档" else "failed"
    except sqlite3.Error:
        status = "failed"
    else:
        # The project owns execution/recovery once the inbox transaction commits.
        status = "accepted"
    settle(receipt, status)
