"""Forge owns watches and retries. Keep only its latest projection and inbox receipts."""

import asyncio
import contextvars
import json
import re
import sqlite3
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException

from neko_plugin_sdk import redact_secret_fields, redact_secrets

from . import codex_history, codex_match, desktop_bridge, host, models, store

_threads = {}
_ISSUE = re.compile(r"https?://[^\s<>()\[\]\"'`]+/(?:-/)?issues/\d+")


def set_watches(pid, items, removed=None, info=None):
    data = redact_secret_fields([w for w in items[:50] if isinstance(w, dict)])
    info = info or {}
    projection = {"items": data, "total": max(len(data), int(info.get("total") or 0)),
                  "automatic": info.get("automatic"), "interval": info.get("interval")}
    from . import live

    # Only a matching, successful Forge response proves that the watch changed.
    # Never infer follow-up authorization from this receipt.
    operation_id = None
    result = info.get("result")
    if isinstance(result, dict) and result.get("ok") is True and (port := live.session(pid)):
        for item in port.status()["uncertain"]:
            if (item["action"].endswith(("__follow_git", "__follow_git_task"))
                    and item["operation_id"].replace("-", "") == info.get("request_id")):
                operation_id = item["operation_id"]
                break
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
            """UPDATE projects SET watches=?,last_owner_write=coalesce(?,last_owner_write)
               WHERE id=? AND status!='archived'""", (store.encode(projection), operation_id, pid)
        )
    return operation_id


def projection(row):
    # Older archives may still contain the last projection from before archiving.
    data = [] if row["status"] == "archived" else json.loads(row["watches"])
    return {"items": data, "total": len(data)} if isinstance(data, list) else data


def watches(pid):
    with host.database() as db:
        return projection(store.load(db, pid))["items"]


def followup_id(receipt):
    # Never extend one assignment to unrelated items in a mixed batch.
    changes = json.loads(receipt).get("changes", [])
    refs = {c.get("followup_id") if isinstance(c.get("followup_id"), str) else None for c in changes}
    return refs.pop() if len(refs) == 1 else None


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
    try:
        info = host.ctx.runtime.inspect_repository(workspace["path"], source=workspace["repo"])
    except (OSError, ValueError):
        return None
    if info["branch"] != branch:
        return None
    hostname, name = info["host"], info["repo"]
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
        except (OSError, ValueError, KeyError):
            continue
        if coordinates:
            host.ctx.emit_domain_event(
                "dev_projects.branch_watch_requested",
                dict(target_id="project:" + pid, intent="own_pr", **coordinates),
            )


def settle(receipt, status):
    # This is a terminal receipt, not a recursive invocation of the source hook.
    host.ctx.emit_domain_event(
        "dev_projects.delivery_settled",
        dict(receipt, status=status),
    )


def thread_batch(thread, batch_id, receipt, message):
    async def drain():
        try:
            while pending:
                key = next(iter(pending))
                ack, text, context = pending[key]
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
                ack, _, context = pending.pop(key)
                context.run(settle, ack, status)
        finally:
            _threads.pop(thread, None)

    if thread in _threads:
        _threads[thread][1][batch_id] = (receipt, message, contextvars.copy_context())
    else:
        pending = {batch_id: (receipt, message, contextvars.copy_context())}
        _threads[thread] = (
            asyncio.create_task(drain()),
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
    receipt = dict(request_id=rid, target_id=target, event_keys=keys, delivery_id=data.get("delivery_id", ""))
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
                    "kind": str(c.get("kind") or "")[:32],
                    **({"followup_id": c["followup_id"]} if isinstance(c.get("followup_id"), str) else {})} for c in changes]
    try:
        await send(pid, rid, "forge", text, forge=receipt, batch_id=batch_id, changes=changes)
    except HTTPException as exc:
        status = {404: "missing", 410: "archived", 503: "unavailable"}.get(exc.status_code, "failed")
    except sqlite3.Error:
        status = "unavailable"
    else:
        # The project owns execution/recovery once the inbox transaction commits.
        status = "accepted"
    settle(receipt, status)


def sync_followups(items):
    port = host.ctx.runtime
    completed = []
    if getattr(port, "supports_followup_confirmation", False):
        for item in items:
            pid = item["target_id"].removeprefix("project:")
            ref = item["followup_id"]
            if item.get("revoke"):
                ok = port.revoke_followup(pid, ref)
            else:
                ok = port.followup_confirmed(pid, item["request_id"], ref)
            if ok:
                completed.append(ref)
    return completed


def intake(data):
    """Prepare an idempotent destination. Only batch_ready queues a review turn."""
    action = data["action"]
    if action == "wake_codex_thread":
        sid = codex_history.identifier(data["thread_id"])
        if codex_match.eligible_thread(sid) and desktop_bridge.native_thread_cwd(sid):
            return "thread:" + sid
    elif action == "assign_project":
        pid = data["project_id"]
        with host.database() as db:
            if store.load(db, pid)["status"] != "archived":
                return "project:" + pid
    elif action == "create_project":
        ref = data["ref"]
        rid = str(uuid5(NAMESPACE_URL, "forge-intake:" + data["intake_id"]))
        # A lost receipt may be retried after the title changed.
        with host.database() as db:
            prior = db.execute("SELECT id,status FROM projects WHERE create_id=?", (rid,)).fetchone()
            if prior:
                if prior["status"] == "archived":
                    raise ValueError("项目已归档")
                return "project:" + prior["id"]
        title = (ref["tag"] + " " + codex_match.hint(ref["title"])).strip()
        goal = f"只读核查 {ref['web_url']} 的变更和讨论，汇报结论和建议。未经确认不修改代码、不对外回复。"
        if note := data.get("custom_note"):
            goal += " 核查重点：" + redact_secrets(note)[:500]
        body = models.Create(request_id=rid, title=title, goal=goal)
        project, _ = store.create_once(body, "forge")
        if project["status"] != "archived":
            return "project:" + project["id"]
    raise ValueError("无法关联，请重新检查动态")
