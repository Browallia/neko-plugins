"""The project database is the only queue and completion journal."""
import json
from contextvars import ContextVar
from threading import RLock

from fastapi import HTTPException

from neko_plugin_sdk import redact_secrets

from . import host

# Serialize short transitions with synchronous event publication. Never wait for
# an approval, a model, or an event response while holding this lock.
transition = RLock()
current = ContextVar("project_turn", default=None)
DIRECT = {"user", "decision", "neko"}


def interrupt(db, pid, message_id=None):
    row = db.execute("""SELECT id, source FROM project_messages
        WHERE project_id=? AND status='running' ORDER BY id DESC LIMIT 1""", (pid,)).fetchone()
    if message_id is not None and (not row or row["id"] != message_id):
        raise HTTPException(409, "这次回复已结束，请刷新项目")
    db.execute("UPDATE projects SET turn_epoch=turn_epoch+1 WHERE id=?", (pid,))
    if row:
        # The host delivery protocol has no "stopped" state for callbacks.
        state = "stopped" if row["source"] in DIRECT else "failed"
        db.execute("UPDATE project_messages SET status=? WHERE project_id=? AND status='running'", (state, pid))
        db.execute("DELETE FROM project_threads WHERE project_id=?", (pid,))
        return row["id"]


def stop(pid, message_id, route):
    from . import store

    with transition, host.database(True) as db:
        row = store.load(db, pid)
        interrupt(db, pid, message_id)
        db.execute("UPDATE project_messages SET owner_route=? WHERE id=?",
                   (store.encode(route) if route else None, message_id))
        if row["status"] == "running" and not store.active(db, pid):
            state = "waiting" if json.loads(row["content"])["blocker"] else "idle"
            db.execute("UPDATE projects SET status=?,updated_at=? WHERE id=?", (state, store.now(), pid))


def guard(db, pid):
    """Check inside the write transaction, even after an approval or slow read."""
    from . import runtime

    stamp = current.get()
    if stamp is None and host.ctx.runtime.caller_owner():
        # A CLI bridge request runs on another task. caller_owner also checks
        # the host cancellation token, including after the SQLite writer wait.
        worker = runtime._workers.get(pid)
        if worker is None:
            # An independent SDK caller has no project worker. The host
            # validates its own cancellation token in caller_owner above.
            return
        stamp = worker.stamp
        if not stamp:
            raise HTTPException(409, "这次回复已结束")
    if stamp is None:
        return
    project, epoch = stamp
    if project != pid or not db.execute("""SELECT 1 FROM projects p JOIN project_messages m
        ON m.project_id=p.id WHERE p.id=? AND p.turn_epoch=? AND p.status='running'
        AND m.status='running' AND m.source IN ('user','decision','neko')""", (pid, epoch)).fetchone():
        raise HTTPException(409, "项目要求已变化，请查看最新消息")


def snapshot(pid, tasks=None):
    from . import store

    return {str(t["id"]): [t["attempt"], t["status"]] for t in (store.tasks(pid) if tasks is None else tasks)}


def begin(msg, tasks=None):
    from . import store

    pid = msg["project_id"]
    before = snapshot(pid, tasks)
    with host.database(True) as db:
        if not db.execute("""UPDATE project_messages SET task_snapshot=? WHERE id=? AND status='running'
              AND project_id=? AND EXISTS(SELECT 1 FROM projects WHERE id=? AND turn_epoch=?)""",
              (store.encode(before), msg["id"], pid, pid, msg["epoch"])).rowcount:
            return None
        return reconcile(db, pid, before)


def diff(prior, now):
    if isinstance(prior, list):
        return prior
    return [f"#{key} 第 {attempt} 次" for key, (attempt, state) in now.items()
            if prior.get(key) != [attempt, state]]


def reconcile(db, pid, now):
    # Freeze the last observation before another request can start work.
    # Never attribute later dispatches to the interrupted request.
    rows = db.execute("""SELECT id,task_snapshot FROM project_messages WHERE project_id=?
        AND status IN ('stopped','failed') AND task_snapshot IS NOT NULL ORDER BY id DESC""", (pid,)).fetchall()
    changed = []
    for row in rows:
        prior = json.loads(row["task_snapshot"])
        changes = diff(prior, now)
        if not isinstance(prior, list):
            db.execute("UPDATE project_messages SET task_snapshot=? WHERE id=?",
                       (json.dumps(changes) if changes else None, row["id"]))
        changed.extend(changes)
    return list(dict.fromkeys(changed))


def checks(pid, project=None):
    with host.database() as db:
        rows = db.execute("""SELECT id,text,created_at,task_snapshot FROM project_messages
            WHERE project_id=? AND status IN ('failed','stopped') AND task_snapshot IS NOT NULL
            ORDER BY id DESC LIMIT 10""", (pid,)).fetchall()
    items = []
    now = None
    for row in rows:
        prior = json.loads(row["task_snapshot"])
        if isinstance(prior, dict) and now is None:
            if project and project.get("stale"):
                continue
            now = snapshot(pid, project.get("tasks") if project else None)
        changes = diff(prior, now)
        if changes:
            items.append(dict(message_id=row["id"], label="中断后有变化的任务", location="任务列表",
                              message=redact_secrets(row["text"])[:120] + " · " + "、".join(changes[:10]),
                              created_at=row["created_at"]))
    return items


def review(pid, message_id):
    with host.database(True) as db:
        if not db.execute("""UPDATE project_messages SET task_snapshot=NULL
            WHERE project_id=? AND id=? AND status IN ('failed','stopped') AND task_snapshot IS NOT NULL""",
            (pid, message_id)).rowcount:
            raise HTTPException(409, "任务状态已变化，请刷新后核对")
