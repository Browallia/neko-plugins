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

from . import cards, host, turns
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


def directories(values):
    roots = [local_directory(value) for value in values]
    if any(Path(d).parent == Path(d) or ".git" in Path(d).parts for d in roots):
        raise HTTPException(422, "请选择具体的项目目录")
    return list(dict.fromkeys(roots))


def project_content(row):
    content = json.loads(row["content"])
    # Existing v2 documents have a single checkout. Keep any explicit base as
    # guidance for that checkout, never apply it to another repository.
    content.setdefault("codex_sessions", [])
    old = content.pop("repo_path", None)
    content.setdefault("workdirs", [old] if old else [])
    return content


def load(db, pid):
    row = db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not row:
        raise HTTPException(404, "未找到项目")
    return row


def snapshot(row):
    return dict(
        project_content(row),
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
    def waiting(db):
        row = load(db, pid)
        if row["status"] == "archived":
            raise HTTPException(409, "项目已归档")
        prior = db.execute("SELECT wait_ref FROM project_follows WHERE project_id=?", (pid,)).fetchone()
        return row, prior[0] if prior else None

    with database() as db:
        _, ref = waiting(db)
    if ref:
        if action == "add":
            raise HTTPException(409, "已在等待验收，请先取消原关注")
        if not host.ctx.continuations.cancel(ref):
            raise HTTPException(409, "暂时无法取消，请重试")
    with database(True) as db:
        row, current = waiting(db)
        if current != ref:
            raise HTTPException(409, "关注已变化，请重新查看")
        db.execute("INSERT OR REPLACE INTO project_follows VALUES(?,?,?,?)",
                   (pid, action == "remove", row["revision"], continue_with))
    return {"project_id": pid, "following": action == "add", "waiting": bool(continue_with)}


def read(pid):
    with database() as db:
        return snapshot(load(db, pid))


def watch_status(data):
    """Computed on read, independent of owner activity and document revisions."""
    watches = data if isinstance(data, list) else data.get("items", [])
    open_items = [w for w in watches if w.get("last_state") not in ("closed", "merged")]
    if not open_items:
        return None
    info = {} if isinstance(data, list) else data
    if info.get("automatic") is False:
        return "Git 自动检查已关闭"
    if any(w.get("enabled") is False or w.get("check_failed") for w in open_items):
        return "Git 检查异常"
    if not info.get("automatic") or len(watches) < info.get("total", 0):
        return "Git 检查待核实"
    try:
        now_utc = datetime.now(UTC)
        latest = min(datetime.fromisoformat(w["checked_at"]) for w in open_items)
        if (now_utc - latest).total_seconds() > 2 * (info.get("interval") or 180):
            return "Git 检查已延迟"
    except (KeyError, ValueError, TypeError):
        return "Git 检查待核实"
    return f"正在关注 {len(open_items)} 条 Git 动态"


def projects(include_archived=True, *, with_watches=False):
    with database() as db:
        return [
            dict(snapshot(row), watch_status=None if row["status"] == "archived" else watch_status(json.loads(row["watches"])))
            if with_watches else snapshot(row)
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


def detail(project, *, current=None):
    # Task rows are never saved in the plugin. A failed read is not an empty queue.
    try:
        if current is None:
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
            "watch_status",
        )
        if key in project
    }
    if not project.get("stale"):
        result["task_count"] = len(project["tasks"])
    return result


def message_page(pid, before=None, after=0):
    with database() as db:
        project = load(db, pid)
        rows = db.execute(
            """SELECT id,role,text,status,created_at,forge,owner_route,source='task' AS task_receipt,
                   request_id,
                   request_id=? AND role!='assistant' AS initial
                   FROM project_messages
               WHERE project_id=? AND id>? AND id<? ORDER BY id DESC LIMIT 41""",
            (project["create_id"], pid, after, before if before is not None else 2**63 - 1),
        ).fetchall()
        # Only the user's own failed inputs may return to the editor. Never
        # resubmit a receipt, forge event or permission decision as a user turn.
        retry = {}
        for row in rows[:40]:
            if row["role"] != "assistant" or row["status"] != "failed" or not row["owner_route"]:
                continue
            if not json.loads(row["owner_route"]).get("failure_kind"):
                continue
            original = db.execute("""SELECT text FROM project_messages
                WHERE project_id=? AND request_id=? AND role='user' AND source='user' AND status='failed'""",
                (pid, row["request_id"])).fetchone()
            if original:
                retry[row["id"]] = original["text"]
    items = []
    for row in reversed(rows[:40]):
        item = dict(row)
        item.pop("request_id")
        if item["id"] in retry:
            item["retry_text"] = retry[item["id"]]
        if route := item.pop("owner_route"):
            item["owner_route"] = json.loads(route)
        if item.pop("task_receipt"):
            item["task_receipt"] = True
        if item.pop("initial"):
            item["initial"] = True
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
    # Bind before publication. Never take the host writer under the plugin writer.
    pid = "proj-" + uuid4().hex
    if source in ("user", "neko"):
        with database() as db:
            exists = db.execute("SELECT 1 FROM projects WHERE create_id=?", (body.request_id,)).fetchone()
        if not exists:
            host.ctx.runtime.bind_session_input(pid, body.request_id, redact_secrets(body.goal))
    return _create(pid, body, source, fields, fingerprint)


def _create(pid, body, source, fields, fingerprint):
    with database(True) as db:
        prior = db.execute(
            "SELECT * FROM projects WHERE create_id=?", (body.request_id,)
        ).fetchone()
        if prior:
            if prior["fingerprint"] != fingerprint:
                raise HTTPException(409, "请求编号已用于其他项目")
            return snapshot(prior), False
        sid = fields.pop("session_id", None)
        fields["workdirs"] = directories(body.workdirs)
        content = redact_secret_fields(
            dict(
                fields,
                title=body.title or " ".join(body.goal.split())[:40],
                summary="",
                next_step="",
                blocker="",
                codex_sessions=[sid] if sid else [],
                tracks=[],
                criteria=[],
            )
        )
        db.execute(
            """INSERT INTO projects(id,create_id,fingerprint,revision,status,content,updated_at)
               VALUES(?,?,?,1,?,?,?)""",
            (pid, body.request_id, fingerprint, "idle" if source == "forge" else "running", encode(content), now()),
        )
        # The first Git batch supplies the actual unread messages and starts the worker.
        if source != "forge":
            insert(db, pid, body.request_id, source, body.goal)
        return snapshot(load(db, pid)), True


def enqueue(pid, rid, source, text, *, forge=None, batch_id=None, changes=None, receipt_key=None):
    with turns.transition:
        if source in turns.DIRECT:
            with database() as db:
                state = load(db, pid)["status"]
                duplicate = db.execute("SELECT 1 FROM project_messages WHERE project_id=? AND request_id=?",
                                       (pid, rid)).fetchone()
            if not duplicate and state not in ("paused", "archived"):
                host.ctx.runtime.bind_session_input(pid, rid, redact_secrets(text))
        return _enqueue(pid, rid, source, text, forge=forge, batch_id=batch_id, changes=changes,
                        receipt_key=receipt_key)


def _enqueue(pid, rid, source, text, *, forge, batch_id, changes, receipt_key):
    with database(True) as db:
        project = load(db, pid)
        status = project["status"]
        if source == "forge" and status != "archived" and project["watch_reset"]:
            raise HTTPException(503, "正在同步归档前的 Git 关注，请稍后重试")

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
            raise HTTPException(410, "项目已归档")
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
        interrupted = turns.interrupt(db, pid) if source in turns.DIRECT else None
        row = insert(db, pid, rid, source, text, forge=forge, batch_id=batch_id)
        if receipt_key:
            db.execute("UPDATE project_messages SET receipt_key=? WHERE id=?", (encode(receipt_key), row["id"]))
        db.execute(
            "UPDATE projects SET status=?,updated_at=? WHERE id=?",
            ("paused" if status == "paused" else "running", now(), pid),
        )
        return dict(receipt(row), interrupted=interrupted)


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


def check_codex_project(project, *, owner=False):
    if project["status"] == "archived" or (owner and project["status"] == "paused"):
        raise HTTPException(409, "项目当前不可访问，请刷新后重试")


def link_codex_session(pid, sid, expected_revision, *, owner, check_access):
    from . import codex_history

    def needs_append(project):
        check_codex_project(project, owner=owner)
        if sid in project["codex_sessions"]:
            return False
        if project["revision"] != expected_revision:
            raise HTTPException(409, "项目已更新，请刷新后再关联")
        if len(project["codex_sessions"]) >= 12:
            raise HTTPException(422, "每个项目最多关联 12 条 Codex 会话")
        return True

    check_access()
    initial = read(pid)
    append = needs_append(initial)
    page = codex_history.read(sid)
    if append:
        # A grant may expire while BEGIN IMMEDIATE waits. Recheck after acquiring
        # the writer. The scoped SDK check is in-memory and never loads history.
        with database(True) as db:
            row = load(db, pid)
            if row["status"] != initial["status"]:
                raise HTTPException(409, "项目状态已变更，请刷新后重试")
            if needs_append(snapshot(row)):
                content = json.loads(row["content"])
                content.setdefault("codex_sessions", []).append(sid)
                check_access()
                db.execute("UPDATE projects SET content=?,revision=revision+1,updated_at=? WHERE id=?",
                           (encode(content), now(), pid))
                turns.guard(db, pid)
    current = read(pid)
    check_codex_project(current, owner=owner)
    if current["status"] != initial["status"]:
        raise HTTPException(409, "项目状态已变更，请刷新后重试")
    if sid not in current["codex_sessions"]:
        raise HTTPException(403, "这条会话已解除关联")
    check_access()
    return dict(page, linked=True, project_id=pid, revision=current["revision"])


class RunningProject(HTTPException):
    def __init__(self):
        super().__init__(409, "项目正在运行，请先暂停后再归档")


def check_batch_status(db, row):
    if row["status"] == "running" or db.execute(
        "SELECT 1 FROM project_messages WHERE project_id=? AND status='running'", (row["id"],)
    ).fetchone():
        raise RunningProject()


def update(pid, body, *, owner=False, decision=None, batch=False):
    with turns.transition:
        decision_id = str(uuid4()) if decision else None
        if decision and body.action != "pause":
            host.ctx.runtime.bind_session_input(pid, decision_id, redact_secrets(decision))
        return _update(pid, body, owner, decision, batch, decision_id)


def _update(pid, body, owner, decision, batch, decision_id):
    restoring = body.action == "unarchive"
    if restoring and (owner or decision or body.model_fields_set - {"action", "expected_revision"}):
        raise HTTPException(409, "请单独恢复项目")
    if body.codex_sessions is not None:
        if owner:
            raise HTTPException(403, "请用户在项目中关联原会话")
        from . import codex_history
        existing = read(pid)["codex_sessions"]
        for sid in set(body.codex_sessions) - set(existing):
            codex_history.read(sid)
    if body.workdirs is not None and owner:
        raise HTTPException(403, "项目负责人不能更改可用的工作目录")
    changes = redact_secret_fields(body.changes())
    if body.codex_sessions is not None:
        changes["codex_sessions"] = list(dict.fromkeys(body.codex_sessions))
    if body.workdirs is not None:
        changes["workdirs"] = directories(body.workdirs)
    if not changes and not body.action:
        raise HTTPException(422, "请填写要修改的内容")
    # Never acquire a host DB lock while holding the plugin DB writer.
    if "tracks" in changes or "criteria" in changes:
        if body.expected_revision != read(pid)["revision"]:
            raise HTTPException(409, "项目已更新，请刷新后再修改")
        check_evidence(pid, changes)
    receipts = []
    archive_ref = None
    if body.action == "archive":
        with database() as db:
            row = load(db, pid)
            if batch:
                check_batch_status(db, row)
            if owner or row["status"] == "archived" or body.expected_revision != row["revision"]:
                raise HTTPException(409, "项目已更新，请刷新后再修改")
            follow_row = db.execute("SELECT wait_ref FROM project_follows WHERE project_id=?", (pid,)).fetchone()
            archive_ref = follow_row[0] if follow_row else None
        if archive_ref and not host.ctx.continuations.cancel(archive_ref):
            raise HTTPException(409, "暂时无法取消后续动作，请重试")
    with database(True) as db:
        row = load(db, pid)
        status = row["status"]
        if batch:
            check_batch_status(db, row)
        if body.expected_revision != row["revision"]:
            raise HTTPException(409, "项目已更新，请刷新后再修改")
        if (status == "archived") != restoring or (owner and (status == "paused" or body.action)):
            raise HTTPException(409, "项目当前不可修改")
        content = project_content(row)
        if "workdirs" in changes:
            if db.execute(
                "SELECT 1 FROM project_messages WHERE project_id=? AND status='running'", (pid,)
            ).fetchone():
                raise HTTPException(409, "负责人正在处理消息，请等本轮结束后再更改目录")
            if content["workdirs"][:1] != changes["workdirs"][:1]:
                content.pop("default_branch", None)
        if body.action == "archive":
            db.execute("UPDATE projects SET turn_epoch=turn_epoch+1 WHERE id=?", (pid,))
            db.execute("DELETE FROM project_threads WHERE project_id=?", (pid,))
            db.execute("UPDATE project_messages SET task_snapshot=NULL WHERE project_id=?", (pid,))
        elif decision or body.action == "pause":
            turns.interrupt(db, pid)
        if decision:
            if not content["blocker"] or status == "paused":
                raise HTTPException(409, "待确认事项已变化")
            insert(
                db,
                pid,
                decision_id,
                "decision",
                decision,
                status="done" if body.action == "pause" else "queued",
            )
        previous = content["summary"]
        removed_sessions = (set(content["codex_sessions"]) - set(changes["codex_sessions"])
                            if "codex_sessions" in changes else set())
        content.update(changes)
        if body.announce:
            if (body.action or content["blocker"].strip() or not content["summary"].strip()
                    or previous.strip() == content["summary"].strip()):
                raise HTTPException(422, "请更新进展摘要，待确认的问题单独提交")
            if status == "paused":
                raise HTTPException(409, "请先恢复项目")
            # Snapshot display text in the existing outbox so a retry after a rename
            # publishes the same message. Never persist it in the project document.
            text = encode(cards.announcement(content, body.announcement_text))
            db.execute("INSERT INTO project_announcements VALUES(?,?,?,?)",
                       (pid, row["revision"] + 1, body.announce, text))
        stamp = now()
        if restoring:
            content.pop("archived_at", None)
            status = "waiting" if content["blocker"] else "idle"
        elif body.action == "archive":
            status = "archived"
            content["archived_at"] = stamp
            pending = db.execute("DELETE FROM project_follows WHERE project_id=? RETURNING wait_ref", (pid,)).fetchone()
            if (pending[0] if pending else None) != archive_ref:
                raise HTTPException(409, "关注已变化，请重新查看")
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
            """UPDATE projects SET status=?,content=?,revision=revision+1,updated_at=?,watches=?
               WHERE id=?""",
            (status, encode(content), stamp, "[]" if restoring or status == "archived" else row["watches"], pid),
        )
        # A restore includes the preceding archive, even if Git was offline for both.
        if restoring or status == "archived":
            db.execute("UPDATE projects SET watch_reset=revision WHERE id=?", (pid,))
        if owner:
            turns.guard(db, pid)
        # Expire queued and in-flight grants before another writer can relink.
        invalidate = getattr(host.ctx.runtime, "invalidate_codex_session_access", None)
        if invalidate:
            for sid in removed_sessions:
                try:
                    invalidate(sid, project_id=pid)
                except PermissionError:
                    # Losing history permission must not prevent removing references.
                    pass
        return snapshot(load(db, pid)), receipts


def owner_preference(db, pid):
    row = db.execute(
        "SELECT provider,model,effort,revision FROM project_owner_routes WHERE project_id=?", (pid,)
    ).fetchone()
    override = dict(provider=row["provider"], model=row["model"]) if row and row["provider"] else None
    if override and row["effort"]:
        override["effort"] = row["effort"]
    return dict(revision=row["revision"] if row else 0, override=override)


def read_preference(pid):
    with database() as db:
        load(db, pid)
        return owner_preference(db, pid)


def save_preference(pid, change):
    with database(True) as db:
        load(db, pid)
        if owner_preference(db, pid)["revision"] != change.expected_revision:
            raise HTTPException(409, "模型设置已在其他窗口修改，请刷新后重试")
        route = change.route
        db.execute(
            """INSERT INTO project_owner_routes(project_id,provider,model,effort,revision,updated_at)
               VALUES(?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET
               effort=excluded.effort, provider=excluded.provider, model=excluded.model,
               revision=excluded.revision, updated_at=excluded.updated_at""",
            (pid, route.provider if route else None, route.model if route else None,
             route.effort if route else None, change.expected_revision + 1, now()),
        )
        return owner_preference(db, pid)


def owner_thread(pid, route):
    with database() as db:
        row = db.execute(
            "SELECT thread_id,materials_hash FROM project_threads WHERE project_id=? AND route=?", (pid, route)
        ).fetchone()
        return tuple(row) if row else (None, None)


def claim(pid, batch=False):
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
        while True:
            msg = db.execute("""SELECT * FROM project_messages WHERE project_id=? AND status='queued'
                ORDER BY CASE WHEN source IN ('user','decision','neko') THEN 0 ELSE 1 END, id LIMIT 1""",
                (pid,)).fetchone()
            if not msg or not msg["receipt_key"] or not db.execute("""SELECT 1 FROM project_committed_receipts
                WHERE project_id=? AND subtask_id=? AND attempt=?""", (pid, *json.loads(msg["receipt_key"]))).fetchone():
                break
            db.execute("UPDATE project_messages SET status='done' WHERE id=?", (msg["id"],))
        if not msg:
            status = "waiting" if json.loads(row["content"])["blocker"] else "idle"
            db.execute("UPDATE projects SET status=? WHERE id=?", (status, pid))
            return None
        epoch = db.execute("UPDATE projects SET turn_epoch=turn_epoch+1 WHERE id=? RETURNING turn_epoch",
                           (pid,)).fetchone()[0]
        # Only user posts may share one turn. Keep every individual inbox row
        # for history, cancellation and recovery. Never fold in relay messages.
        rows = [msg]
        if batch and msg["source"] == "user":
            for pending in db.execute("""SELECT * FROM project_messages
                    WHERE project_id=? AND status='queued' AND id>? AND source IN ('user','decision','neko')
                    ORDER BY id""", (pid, msg["id"])):
                if pending["source"] != "user":
                    break
                rows.append(pending)
        db.executemany("UPDATE project_messages SET status='running',owner_route=NULL WHERE id=?",
                       [(r["id"],) for r in rows])
        msg = dict(rows[-1], epoch=epoch, status="running")
        if len(rows) > 1:
            msg["input_batch"] = [(r["request_id"], r["text"]) for r in rows]
        # Filter by the original request before LIMIT. A background reply can
        # quote the incoming event, so omit both halves from interactive history.
        history = db.execute(
            """SELECT source,role,text AS content FROM project_messages
               WHERE project_id=? AND (status='done' OR (status='stopped' AND source IN ('user','decision','neko'))) AND (request_id!=? OR role='assistant')
               AND (? OR EXISTS (
                   SELECT 1 FROM project_messages origin
                   WHERE origin.project_id=project_messages.project_id
                     AND origin.request_id=project_messages.request_id
                     AND origin.role!='assistant' AND origin.source IN ('user','neko','decision')
               ))
               ORDER BY id DESC LIMIT 16""",
            (pid, row["create_id"], msg["source"] not in turns.DIRECT),
        ).fetchall()
        msg = dict(msg, preference=owner_preference(db, pid))
        # A burst of callbacks can push the last correction out of recent history.
        if msg["source"] in {"task", "forge"}:
            latest = db.execute(
                """SELECT text FROM project_messages WHERE project_id=? AND status='done'
                   AND source IN ('user','decision','neko') AND request_id!=?
                   ORDER BY id DESC LIMIT 1""", (pid, row["create_id"]),
            ).fetchone()
            if latest:
                msg["latest_input"] = latest["text"]
        return dict(row), msg, [dict(r) for r in reversed(history)]


def finish(msg, status, text):
    pid = msg["project_id"]
    with database(True) as db:
        row = load(db, pid)
        if msg["epoch"] != row["turn_epoch"] or not db.execute(
            "UPDATE project_messages SET status=? WHERE id=? AND project_id=? AND status='running'",
            (status, msg["id"], pid),
        ).rowcount:
            return False
        if msg.get("input_batch"):
            db.execute("""UPDATE project_messages SET status=?
                          WHERE project_id=? AND status='running' AND source='user'""",
                       ("queued" if status == "budget" else status, pid))
        if status not in ("failed", "stopped"):
            db.execute("UPDATE project_messages SET task_snapshot=NULL WHERE id=?", (msg["id"],))
        if status == "budget":
            db.execute("UPDATE project_messages SET status='queued',owner_route=? WHERE id=?",
                       (encode(dict(msg.get("owner_route") or {}, budget_blocked=True)), msg["id"]))
            db.execute("UPDATE projects SET status='paused' WHERE id=?", (pid,))
            return True
        if status == "queued":
            return True  # No progress to report; preserve project ordering.
        # Acknowledging a receipt alone must not replace the last real thread.
        if text is not None:
            db.execute(
                """INSERT INTO project_messages(project_id,request_id,source,role,text,status,created_at,owner_route)
                   VALUES(?,?,'owner','assistant',?,?,?,?)""",
                (pid, msg["request_id"], redact_secrets(text), status, now(),
                 encode(msg["owner_route"]) if msg.get("owner_route") else None),
            )
            if status == "done" and text.strip():
                for tid, attempt in msg.get("_results", ()):
                    db.execute("INSERT OR IGNORE INTO project_committed_receipts VALUES(?,?,?)",
                               (pid, tid, attempt))
            # Commit a binding with the reply, never from a cancelled or archived worker.
            if status == "done" and msg["source"] in turns.DIRECT and msg.get("_owner_thread"):
                db.execute(
                    """INSERT INTO project_threads(project_id,route,thread_id,materials_hash) VALUES(?,?,?,?)
                       ON CONFLICT(project_id) DO UPDATE SET route=excluded.route,
                           thread_id=excluded.thread_id,materials_hash=excluded.materials_hash""",
                    (pid, *msg["_owner_thread"]),
                )
            elif (status == "done" and msg["source"] in turns.DIRECT) or msg.get("_resume_failed"):
                db.execute("DELETE FROM project_threads WHERE project_id=?", (pid,))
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
        db.execute("""DELETE FROM project_threads WHERE project_id IN (
            SELECT project_id FROM project_messages WHERE status='running')""")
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
