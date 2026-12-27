"""One SQLite transaction per document change or inbox transition."""

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from neko_plugin_sdk import redact_secret_fields, redact_secrets

from . import host
from .host import database


def now():
    return datetime.now(UTC).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def local_directory(value):
    try:
        path = Path(value).expanduser()
        if path.is_absolute() and ".." not in path.parts and path.is_dir():
            resolved = str(path.resolve(strict=True))
            if redact_secrets(resolved) == resolved:
                return resolved
    except (ValueError, RuntimeError, OSError):
        pass
    raise HTTPException(422, "请选择可用的本机目录")


def load(db, pid):
    row = db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not row:
        raise HTTPException(404, "未找到项目")
    return row


def snapshot(row):
    return dict(
        json.loads(row["content"]),
        id=row["id"],
        status=row["status"],
        revision=row["revision"],
        updated_at=row["updated_at"],
    )


def follow(pid, action, continue_with=None):
    if action != "add" and continue_with is not None:
        raise ValueError("仅添加关注时可安排后续动作")
    if action == "list":
        with database() as db:
            rows = db.execute("""SELECT p.id, json_extract(p.content,'$.title') AS title,
                f.wait_ref IS NOT NULL AS waiting FROM projects p
                LEFT JOIN project_follows f ON f.project_id=p.id
                WHERE p.status!='archived' AND COALESCE(f.muted,0)=0
                ORDER BY p.updated_at DESC LIMIT 30""").fetchall()
            return {"items": [dict(row) for row in rows]}
    if not pid or action not in ("add", "remove"):
        raise ValueError("请指定项目和关注操作")
    with database(True) as db:
        row = load(db, pid)
        if row["status"] == "archived":
            raise HTTPException(409, "项目已归档")
        prior = db.execute("SELECT wait_ref FROM project_follows WHERE project_id=?", (pid,)).fetchone()
        if prior and prior[0]:
            if action == "add":
                raise HTTPException(409, "已在等待验收，请先取消原关注")
            if not host.ctx.continuations.cancel(prior[0]):
                raise HTTPException(409, "暂时无法取消，请重试")
        db.execute("INSERT OR REPLACE INTO project_follows VALUES(?,?,?,?)",
                   (pid, action == "remove", row["revision"], continue_with))
    return {"project_id": pid, "following": action == "add", "waiting": bool(continue_with)}


def read(pid):
    with database() as db:
        return snapshot(load(db, pid))


def projects(include_archived=True):
    with database() as db:
        return [
            snapshot(row)
            for row in db.execute(
                "SELECT * FROM projects WHERE ? OR status!='archived' ORDER BY updated_at DESC",
                (include_archived,),
            )
        ]


def tasks(pid):
    try:
        return redact_secret_fields(host.ctx.runtime.list_tasks(pid))
    except PermissionError:
        raise
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        raise HTTPException(503, "暂时无法读取项目任务") from exc


def completed_ids(current):
    # A clean process exit can still represent a partial or blocked delivery.
    return {
        t["id"]
        for t in current
        if t["status"] == "done" and t.get("delivery_status") == "done"
    }


def detail(project):
    # Task rows are never saved in the plugin. A failed read is not an empty queue.
    try:
        current = tasks(project["id"])
    except HTTPException as exc:
        if exc.status_code < 500:
            raise
        # Only explicit task evidence depends on the task service being available.
        project = dict(project, stale=True)
        current = []
    # A retry or a corrected delivery can invalidate previously recorded evidence.
    completed = completed_ids(current)
    criteria = [
        dict(c, verified=c["verified"] and supported(c["evidence"], completed))
        for c in project["criteria"]
    ]
    status = project["status"]
    if status == "idle":
        states = {t["status"] for t in current} | {
            t.get("delivery_status") for t in current
        }
        if states & {"queued", "running"}:
            status = "running"
        elif states & {"waiting_approval", "waiting_auth", "paused_budget"}:
            status = "waiting"
    return dict(project, status=status, tasks=current, criteria=criteria)


def list_item(project):
    """The workbench list needs progress and counts, not full task cards."""
    item = detail(project)
    item["tasks"] = [
        {k: task[k] for k in ("id", "status", "delivery_status") if k in task}
        for task in item["tasks"]
    ]
    return item


def summary(project):
    result = {
        key: project[key]
        for key in (
            "id",
            "title",
            "revision",
            "status",
            "summary",
            "next_step",
            "blocker",
            "updated_at",
            "stale",
        )
        if key in project
    }
    if not project.get("stale"):
        result["task_count"] = len(project["tasks"])
    return result


def message_page(pid, before=None, after=0):
    with database() as db:
        load(db, pid)
        rows = db.execute(
            """SELECT id,role,text,status,created_at,forge FROM project_messages
               WHERE project_id=? AND id>? AND id<? ORDER BY id DESC LIMIT 41""",
            (pid, after, before if before is not None else 2**63 - 1),
        ).fetchall()
    items = []
    for row in reversed(rows[:40]):
        item = dict(row)
        receipt = item.pop("forge")
        if receipt and (changes := json.loads(receipt).get("changes")):
            # Never expose routing instructions, retry keys or raw event payloads.
            item["changes"] = [{k: c[k] for k in ("ref", "text", "kind") if k in c} for c in changes]
            item["text"] = "Git 协作动态"
        items.append(item)
    return {"items": items, "has_more": len(rows) > 40}


def messages(pid):
    with database() as db:
        load(db, pid)
        return [
            dict(row)
            for row in db.execute(
                """SELECT id,role,text,status,created_at FROM project_messages
               WHERE project_id=? ORDER BY id""",
                (pid,),
            )
        ]


def insert(db, pid, rid, source, text, *, status="queued", forge=None, batch_id=None):
    role = "user" if source == "user" else "system"
    return db.execute(
        """INSERT INTO project_messages
           (project_id,request_id,source,role,text,status,created_at,forge,batch_id)
           VALUES(?,?,?,?,?,?,?,?,?) RETURNING id,role,text,status,created_at""",
        (
            pid,
            rid,
            source,
            role,
            redact_secrets(text),
            status,
            now(),
            encode(forge) if forge else None,
            batch_id,
        ),
    ).fetchone()


def create(body, source):
    return create_once(body, source)[0]


def create_once(body, source):
    fields = body.model_dump(exclude={"request_id"})
    fingerprint = hashlib.sha256(encode(fields).encode()).hexdigest()
    with database(True) as db:
        prior = db.execute(
            "SELECT * FROM projects WHERE create_id=?", (body.request_id,)
        ).fetchone()
        if prior:
            if prior["fingerprint"] != fingerprint:
                raise HTTPException(409, "请求编号已用于其他项目")
            return snapshot(prior), False
        if body.repo_path:
            fields["repo_path"] = local_directory(body.repo_path)
        content = redact_secret_fields(
            dict(
                fields,
                title=body.title or " ".join(body.goal.split())[:40],
                summary="",
                next_step="",
                blocker="",
                document="",
                tracks=[],
                criteria=[],
            )
        )
        pid = "proj-" + uuid4().hex
        db.execute(
            """INSERT INTO projects(id,create_id,fingerprint,revision,status,content,updated_at)
               VALUES(?,?,?,1,'running',?,?)""",
            (pid, body.request_id, fingerprint, encode(content), now()),
        )
        insert(db, pid, body.request_id, source, body.goal)
        return snapshot(load(db, pid)), True


def enqueue(pid, rid, source, text, *, forge=None, batch_id=None, changes=None):
    with database(True) as db:
        status = load(db, pid)["status"]

        def receipt(row, duplicate=False):
            message = dict(row)
            message.pop("source", None)
            message.pop("event_key", None)
            return dict(
                deduplicated=duplicate,
                message=message,
                wake=status != "paused" and row["status"] == "queued",
            )

        if status == "archived" and source == "forge":
            raise HTTPException(409, "项目已归档")
        if source == "forge" and forge and forge.get("event_keys"):
            # Transport retries may change the batch, attempt, or wording.
            # Use the keys already stored with the inbox row, including failed
            # turns that may have performed external actions before interruption.
            keys = forge["event_keys"]
            known = db.execute(
                """SELECT m.id,m.role,m.text,m.status,m.created_at,k.value AS event_key
                   FROM project_messages m JOIN json_each(m.forge,'$.event_keys') k
                   WHERE m.project_id=? AND m.source='forge' AND m.forge IS NOT NULL
                     AND k.value IN (SELECT value FROM json_each(?))""",
                (pid, encode(keys)),
            ).fetchall()
            seen = {row["event_key"] for row in known}
            fresh = []
            for i, key in enumerate(keys):
                if key not in seen:
                    fresh.append(i)
                    seen.add(key)
            if not fresh:
                return receipt(known[0], True)
            if len(fresh) != len(keys):
                if not changes:
                    raise HTTPException(409, "请按事件提供本次新增的变化")
                forge = dict(forge, event_keys=[keys[i] for i in fresh])
                text = "Git 新动态\n" + "\n".join(
                    f'{changes[i]["ref"]} · {changes[i]["text"]}' for i in fresh
                )
            if changes:
                forge = dict(forge, changes=[changes[i] for i in fresh])
        prior = db.execute(
            """SELECT id,role,text,status,created_at,source FROM project_messages
               WHERE project_id=? AND request_id=? AND role!='assistant'""",
            (pid, rid),
        ).fetchone()
        if prior:
            if prior["source"] != source or prior["text"] != redact_secrets(text):
                raise HTTPException(409, "请求编号已用于其他消息")
            return receipt(prior, True)
        if status == "archived" and source == "task":
            row = insert(db, pid, rid, source, text, status="archived")
            return receipt(row)
        if status == "archived" or (
            status == "paused" and source not in {"task", "forge"}
        ):
            raise HTTPException(
                409, "项目已归档" if status == "archived" else "请先恢复项目"
            )
        if batch_id and not forge:
            # A new attempt after a lost Forge acknowledgement must not replay a turn.
            previous = db.execute(
                """SELECT id,role,text,status,created_at FROM project_messages
                   WHERE project_id=? AND batch_id=? AND status!='failed' LIMIT 1""",
                (pid, batch_id),
            ).fetchone()
            if previous:
                return receipt(previous, True)
        row = insert(db, pid, rid, source, text, forge=forge, batch_id=batch_id)
        db.execute(
            "UPDATE projects SET status=?,updated_at=? WHERE id=?",
            ("paused" if status == "paused" else "running", now(), pid),
        )
        return receipt(row)


TASK_REF = re.compile(r"任务[ \t]*#[ \t]*([0-9]+)")


def supported(evidence, completed):
    # Bare numbers such as #141 can be external issues, not host task IDs.
    return bool(evidence.strip()) and all(
        len(ref) <= 19 and int(ref) in completed for ref in TASK_REF.findall(evidence)
    )


def check_evidence(pid, changes):
    linked = {tid for track in changes.get("tracks", []) for tid in track["task_ids"]}
    verified = [c["evidence"] for c in changes.get("criteria", []) if c["verified"]]
    if not linked and not any(TASK_REF.search(text) for text in verified):
        return
    current = tasks(pid)
    if not linked <= {t["id"] for t in current}:
        raise HTTPException(422, "只能引用当前项目的任务")
    completed = completed_ids(current)
    for evidence in verified:
        if not supported(evidence, completed):
            raise HTTPException(
                422, "验收依据中明确引用的任务必须属于本项目，且已完成并交付通过"
            )


def active(db, pid):
    return db.execute(
        """SELECT 1 FROM project_messages WHERE project_id=?
           AND status IN ('queued','running') LIMIT 1""",
        (pid,),
    ).fetchone()


def update(pid, body, *, owner=False, decision=None):
    changes = redact_secret_fields(body.changes())
    if not changes and not body.action:
        raise HTTPException(422, "请填写要修改的内容")
    # Never acquire a host DB lock while holding the plugin DB writer.
    if "tracks" in changes or "criteria" in changes:
        if body.expected_revision != read(pid)["revision"]:
            raise HTTPException(409, "项目已更新，请刷新后再修改")
        check_evidence(pid, changes)
    receipts = []
    with database(True) as db:
        row = load(db, pid)
        status = row["status"]
        if body.expected_revision != row["revision"]:
            raise HTTPException(409, "项目已更新，请刷新后再修改")
        if status == "archived" or (owner and (status == "paused" or body.action)):
            raise HTTPException(409, "项目当前不可修改")
        content = json.loads(row["content"])
        if decision:
            if not content["blocker"] or status == "paused":
                raise HTTPException(409, "待确认事项已变化")
            insert(
                db,
                pid,
                str(uuid4()),
                "decision",
                f"{content['blocker']}\n决定：{decision}",
                status="done" if body.action == "pause" else "queued",
            )
        previous = content["summary"]
        content.update(changes)
        if body.announce:
            if (body.action or content["blocker"].strip() or not content["summary"].strip()
                    or previous.strip() == content["summary"].strip()):
                raise HTTPException(422, "请更新进展摘要，待确认的问题单独提交")
            if status == "paused":
                raise HTTPException(409, "请先恢复项目")
            text = f'{content["title"][:80]} · {content["summary"][:1200]}'
            if path := content.get("repo_path"):
                text = text.replace(path, "项目目录")
            db.execute("INSERT INTO project_announcements VALUES(?,?,?,?)",
                       (pid, row["revision"] + 1, body.announce, text))
        if body.action == "archive":
            status = "archived"
            pending = db.execute("DELETE FROM project_follows WHERE project_id=? RETURNING wait_ref", (pid,)).fetchone()
            if pending and pending[0] and not host.ctx.continuations.cancel(pending[0]):
                raise HTTPException(409, "暂时无法取消后续动作，请重试")
            db.execute("DELETE FROM project_announcements WHERE project_id=?", (pid,))
            receipts = [
                json.loads(r[0])
                for r in db.execute(
                    """UPDATE project_messages SET status='archived'
                   WHERE project_id=? AND status IN ('queued','running') RETURNING forge""",
                    (pid,),
                )
                if r[0]
            ]
        elif body.action == "pause":
            status = "paused"
        elif body.action == "resume" or status != "paused":
            if active(db, pid):
                status = "running"
            elif content["blocker"]:
                status = "waiting"
            elif status != "failed" or body.action == "resume":
                status = "idle"
        db.execute(
            """UPDATE projects SET status=?,content=?,revision=revision+1,updated_at=?
               WHERE id=?""",
            (status, encode(content), now(), pid),
        )
        return snapshot(load(db, pid)), receipts


def claim(pid):
    with database(True) as db:
        row = load(db, pid)
        if (
            row["status"] != "running"
            or db.execute(
                "SELECT 1 FROM project_messages WHERE project_id=? AND status='running'",
                (pid,),
            ).fetchone()
        ):
            return None
        msg = db.execute(
            """UPDATE project_messages SET status='running' WHERE id=(
               SELECT id FROM project_messages WHERE project_id=? AND status='queued'
               ORDER BY id LIMIT 1) RETURNING *""",
            (pid,),
        ).fetchone()
        if not msg:
            return None
        history = db.execute(
            """SELECT source,role,text AS content FROM project_messages
               WHERE project_id=? AND status='done' ORDER BY id DESC LIMIT 16""",
            (pid,),
        ).fetchall()
        return dict(row), dict(msg), [dict(r) for r in reversed(history)]


def finish(msg, status, text):
    pid = msg["project_id"]
    with database(True) as db:
        row = load(db, pid)
        if not db.execute(
            "UPDATE project_messages SET status=? WHERE id=? AND status='running'",
            (status, msg["id"]),
        ).rowcount:
            return False  # Archived during execution.
        db.execute(
            """INSERT INTO project_messages(project_id,request_id,source,role,text,status,created_at)
               VALUES(?,?,'owner','assistant',?,?,?)""",
            (pid, msg["request_id"], redact_secrets(text), status, now()),
        )
        state = row["status"]
        if state == "running" and not active(db, pid):
            waiting = json.loads(row["content"])["blocker"]
            state = "failed" if status == "failed" else "waiting" if waiting else "idle"
        db.execute(
            "UPDATE projects SET status=?,updated_at=? WHERE id=?", (state, now(), pid)
        )
        return True


def recover():
    # A claimed turn may already have caused side effects. Only replay unclaimed inputs.
    with database(True) as db:
        # An old host Watch input can no longer prove it was not cancelled.
        db.execute("""UPDATE project_messages SET status='failed'
                      WHERE status='running' OR (status='queued' AND source='watch')""")
        db.execute("""UPDATE projects SET status='failed'
            WHERE status='running' AND NOT EXISTS (
                SELECT 1 FROM project_messages WHERE project_id=projects.id AND status='queued'
            )""")
        return [
            r[0] for r in db.execute("SELECT id FROM projects WHERE status='running'")
        ]
