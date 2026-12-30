"""Coordinate the project inbox with the host's execution and permission journal.

The plugin owns the original messages and their order. No host writer is
acquired from inside a project write transaction. Only short admission,
claim and result transitions are serialized, never inference or approval.
"""
import json
from threading import RLock

from fastapi import HTTPException

from neko_plugin_sdk import redact_secrets

from . import host

_transition = RLock()


def session(pid):
    runtime = host.ctx.runtime
    if (getattr(runtime, "supports_live_input", False) is True
            and getattr(runtime, "live_input_version", None) == 1):
        return runtime.live_session(pid)
    return None


def _row(pid, rid):
    with host.database() as db:
        return db.execute(
            "SELECT * FROM project_messages WHERE project_id=? AND request_id=? AND role!='assistant'",
            (pid, rid),
        ).fetchone()


def _confirm(port, item):
    port.confirm(item["request_id"], seq=item["id"], message_id=item["id"])


def accept(pid, rid, source, text, save, *, metadata=None):
    """Prepare before publication, acknowledge only after both stores agree."""
    port = session(pid)
    clean = redact_secrets(text)
    if not port:
        if source in ("user", "decision", "neko"):
            host.ctx.runtime.bind_session_input(pid, rid, clean)
        return save(rid, text)
    with _transition:
        args = {}
        if source == "forge":
            from .forge import followup_id

            receipt = metadata["forge"]
            changes = metadata.get("changes") or []
            keys = receipt["event_keys"]
            with host.database() as db:
                seen = {r[0] for r in db.execute(
                    """SELECT k.value FROM project_messages m, json_each(m.forge,'$.event_keys') k
                       WHERE m.project_id=? AND k.value IN (SELECT value FROM json_each(?))""",
                    (pid, json.dumps(keys)),
                )}
            if len(seen) == len(keys):
                return save(rid, text)
            if seen:
                if len(changes) != len(keys):
                    raise HTTPException(409, "请按事件提供本次新增的变化")
                fresh = [i for i, key in enumerate(keys) if key not in seen]
                changes = metadata["changes"] = [changes[i] for i in fresh]
                keys = [keys[i] for i in fresh]
                metadata["forge"] = dict(receipt, event_keys=keys)
                text = "Git 新动态\n" + "\n".join(f'{c["ref"]} · {c["text"]}' for c in changes)
            args = dict(event_keys=keys, followup_id=followup_id(json.dumps({"changes": changes})))
        try:
            prepared = port.prepare(rid, text, **args)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if prepared["state"] == "overlap":
            raise HTTPException(409, "正在核实上次通知的接收状态")
        rid = prepared["request_id"]
        try:
            result = save(rid, text)
        finally:
            item = _row(pid, rid)
            if item is None:
                if prepared["state"] == "prepared":
                    port.reject(rid)
            elif prepared["state"] == "prepared":
                _confirm(port, item)
        return result


_LABELS = {
    "update_project": "更新项目资料",
    "link_codex_session": "关联 Codex 会话",
    "follow_git": "更改 Git 关注",
    "dispatch_subtask": "派发任务",
    "cancel_subtask": "停止任务",
    "send_subtask_message": "补充任务要求",
    "schedule_continuation": "安排后续任务",
    "cancel_continuation": "取消后续任务",
}


def _action(op):
    name = op["action"].rsplit("__", 1)[-1]
    return "follow_git" if name == "follow_git_task" else name


def _settle(pid, port):
    state = port.status()
    if state["cleanup"]:
        for cleanup in state["cleanup"]:
            try:
                port.reconcile(cleanup["execution_id"], exited=True)
            except HTTPException:
                # The host still tracks this worker. Keep its writes isolated.
                return port.status()
        state = port.status()
    if not state["restricted"] or state["current"] or state["cleanup"]:
        return state
    with host.database() as db:
        saved = db.execute("SELECT last_owner_write FROM projects WHERE id=?", (pid,)).fetchone()[0]
    for op in state["uncertain"]:
        if op["operation_id"] == saved and _action(op) in ("update_project", "link_codex_session", "follow_git"):
            port.reconcile(op["execution_id"], receipts={saved: {"ok": True, "recovered": True}})
            return port.status()
    return state


def checks(pid):
    port = session(pid)
    if not port:
        return False, []
    state = port.status()
    if not state["restricted"] or state["current"]:
        return False, []
    if state["cleanup"]:
        return True, []
    items = []
    with host.database() as db:
        for op in state["uncertain"]:
            msg = db.execute(
                """SELECT id,created_at,text FROM project_messages WHERE project_id=? AND role!='assistant'
                   AND (id=? OR execution_id=?) ORDER BY id=? DESC,id DESC LIMIT 1""",
                (pid, op.get("message_id"), op["execution_id"], op.get("message_id")),
            ).fetchone()
            action = _action(op)
            location = {"update_project": "项目资料", "link_codex_session": "关联会话",
                        "follow_git": "Git 关注列表"}.get(action, "任务列表")
            items.append(dict(execution_id=op["execution_id"], operation_id=op["operation_id"],
                              label=_LABELS.get(action, "项目操作"), location=location,
                              message=redact_secrets(msg["text"])[:160] if msg else "",
                              created_at=msg["created_at"] if msg else None))
    return True, items


def review(pid, body):
    from . import store

    with _transition:
        port = session(pid)
        if not port or store.read(pid)["status"] == "archived":
            raise HTTPException(409, "请先打开可用的项目")
        state = port.status()
        if state["current"] or state["cleanup"] or not any(
            item["operation_id"] == body.operation_id and item["execution_id"] == body.execution_id
            for item in state["uncertain"]
        ):
            raise HTTPException(409, "操作状态已变化，请刷新后核对")
        # Acknowledgement is not success. Cache a non-replayable result for
        # this exact operation so a resumed chain cannot repeat the write.
        port.reconcile(body.execution_id, receipts={body.operation_id: {
            "ok": False, "reviewed": True, "error": "用户已核对，原结果未知。请查看当前状态，不要重复执行。",
        }})


def update(pid, body, **kwargs):
    from . import store

    if body.action not in ("pause", "archive", "unarchive", "resume"):
        return store.update(pid, body, **kwargs)
    # Serialize the document transition with claim/complete, not with inference.
    with _transition:
        result = store.update(pid, body, **kwargs)
        port = session(pid)
        if port:
            if body.action == "archive":
                port.pause()
            elif body.action == "pause":
                # Unlike archival, pause preserves queued deliveries and allows
                # new task receipts while the project worker stays stopped.
                if end := getattr(port, "end_session", None):
                    end()
            elif port.status()["paused"]:
                port.resume()
        return result


def claim(pid):
    from . import store

    port = session(pid)
    if not port:
        return store.claim(pid)
    with _transition:
        with host.database() as db:
            if store.load(db, pid)["status"] != "running":
                return None
        state = _settle(pid, port)
        # Do not repeatedly spend model budget on provisional replies while a
        # cancelled write is still draining or its outcome is unknown.
        if state["restricted"]:
            if state["uncertain"] and not state["cleanup"] and not state["current"]:
                # No more retries until an explicit review or a durable receipt.
                return None
            raise HTTPException(503, "上次操作尚未完成核对，请稍后查看")
        for pending in state["pending"]:
            item = _row(pid, pending["request_id"])
            if item:
                _confirm(port, item)
        while batch := port.next_batch():
            inputs = []
            for receipt in batch:
                item = _row(pid, receipt["request_id"])
                if not item or item["status"] != "queued":
                    raise HTTPException(409, "待处理的消息已变化，请核实会话记录")
                inputs.append({"request_id": item["request_id"], "text": item["text"]})
            ticket = port.start(inputs)
            if ticket["more"]:
                continue
            try:
                claimed = store.claim(pid, ticket=ticket)
                if claimed:
                    return claimed
            except BaseException:
                port.release(ticket["execution_id"])
                raise
            port.release(ticket["execution_id"])
            return None
        return None


def complete(msg, status, answer):
    from . import store

    ticket = msg.get("_ticket")
    if not ticket:
        return store.finish(msg, status, answer)
    pid, execution = msg["project_id"], ticket["execution_id"]
    port = session(pid)
    with _transition:
        state = port.receipt(msg["request_id"])
        if state["state"] == "running" and state["execution_id"] == execution:
            if status == "queued" or port.status()["restricted"]:
                port.release(execution)
            elif msg.get("_returned"):
                try:
                    with port.finish(execution) as guard:
                        if not guard["bind_thread"]:
                            msg.pop("_owner_thread", None)
                        if not store.finish(msg, status, answer):
                            raise HTTPException(409, "回复已过期")
                    return True
                except HTTPException:
                    if port.receipt(msg["request_id"])["state"] == "running":
                        raise
            elif status == "stopped":
                port.stop(execution, msg["id"])
            elif port.fail(execution):
                return store.finish(msg, "failed", answer)
        state = port.receipt(msg["request_id"])
        if state["state"] in ("queued", "buffered"):
            # An interrupted user turn joins the next verified batch. Never
            # store its partial response, nor overwrite the new thread.
            store.finish(msg, "queued", None)
            return status == "queued"
        if state["state"] in ("revoked", "stopped"):
            return store.finish(msg, "stopped", state["reason"] or "已停止本次回复。")
        return False


def recover():
    """Reconcile the two crash windows before the first worker is started."""
    from . import store

    if not getattr(host.ctx.runtime, "supports_live_input", False):
        return store.recover()
    with _transition:
        with host.database() as db:
            projects = db.execute("SELECT id FROM projects WHERE status!='archived'").fetchall()
        for (pid,) in projects:
            port = session(pid)
            state = port.status()
            if state["paused"]:
                # The project was restored but the host was interrupted before resume.
                port.resume()
            for pending in state["pending"]:
                item = _row(pid, pending["request_id"])
                if item:
                    _confirm(port, item)
                else:
                    port.reject(pending["request_id"])
            if current := state["current"]:
                execution = current["execution_id"]
                item = _row(pid, current["request_id"])
                port.recover(execution, committed=bool(item and item["execution_id"] == execution
                                                       and item["status"] in ("done", "failed")))
            _settle(pid, port)
            with host.database() as db:
                rows = db.execute("""SELECT request_id FROM project_messages
                    WHERE project_id=? AND status IN ('queued','running')""", (pid,)).fetchall()
            for (rid,) in rows:
                receipt = port.receipt(rid)
                status = "queued" if receipt and receipt["state"] in ("queued", "buffered") else "failed"
                with host.database(True) as db:
                    db.execute("UPDATE project_messages SET status=? WHERE project_id=? AND request_id=? AND role!='assistant'",
                               (status, pid, rid))
        return store.recover()
