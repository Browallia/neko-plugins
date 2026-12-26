"""Durable, per-conversation inboxes with a single gateway event loop."""

import asyncio
import contextvars
import json
import logging
import re
from contextlib import ExitStack, asynccontextmanager, contextmanager
from uuid import uuid4

from neko_plugin_sdk import PendingMessage, TurnControl, redact_secrets

from . import activities, briefs, codex_sync, desktop_bridge, host, store
from . import git_workspace as git
from .git_workspace import require
from .touches import check_writers

logger = logging.getLogger(__name__)
_workers = {}
_external_batches: dict[tuple[str, str], tuple[str, list[str]]] = {}
_thread_workers = {}
_ISSUE_URL_RE = re.compile(
    r"https?://[^\s<>()\[\]\"'`]+/(?:-/issues/\d+|issues/\d+)"
)


def register_external_batch(pid, request_id, event_keys, target_id):
    key = (pid, request_id)
    if key in _external_batches:
        return False
    _external_batches[key] = (target_id, event_keys)
    return True


def _settle(target_id, request_id, event_keys, status):
    # The host rejects A -> B -> A. A terminal receipt is a new root event,
    # including immediate archive checks and acknowledgements of stale retries.
    contextvars.Context().run(
        host.ctx.emit_domain_event,
        "dev_projects.delivery_settled",
        dict(
            target_id=target_id,
            request_id=request_id,
            event_keys=event_keys,
            status=status if status in ("done", "archived") else "failed",
        ),
    )


def settle_project_batch(pid, request_id, status):
    batch = _external_batches.pop((pid, request_id), None)
    if batch:
        target_id, keys = batch
        _settle(target_id, request_id, keys, status)


def settle_batch_now(target_id, request_id, event_keys, status):
    """Emit a root-context delivery_settled receipt without needing prior registration."""
    _settle(target_id, request_id, event_keys, status)


async def start_thread_batch(thread_id, request_id, event_keys, message):
    target_id = "thread:" + thread_id
    try:
        cwd = await asyncio.to_thread(codex_sync.native_thread_cwd, thread_id)
    except Exception:
        _settle(target_id, request_id, event_keys, "failed")
        return
    if cwd is None:
        _settle(target_id, request_id, event_keys, "archived")
        return

    # Serialize native resumes without creating any project or desktop_threads row.
    if thread_id in _thread_workers:
        _, pending = _thread_workers[thread_id]
        pending.setdefault(request_id, (event_keys, message))
        return
    pending = {request_id: (event_keys, message)}

    async def drain():
        try:
            while pending:
                rid = next(iter(pending))
                keys, text = pending[rid]
                try:
                    # Queued turns may have been archived while the previous turn ran.
                    path = cwd
                    if rid != request_id:
                        path = await asyncio.to_thread(codex_sync.native_thread_cwd, thread_id)
                    if path is None:
                        status = "archived"
                    else:
                        status = await desktop_bridge.send_thread_turn(thread_id, text, path)
                except Exception:
                    status = "failed"
                del pending[rid]
                _settle(target_id, rid, keys, status)
        finally:
            _thread_workers.pop(thread_id, None)

    task = asyncio.create_task(drain(), context=contextvars.Context())
    _thread_workers[thread_id] = (task, pending)


def message(row):
    return {
        **{
            k: row[k]
            for k in (
                "id",
                "request_id",
                "role",
                "text",
                "status",
                "created_at",
                "reply_to",
                "quoted_role",
                "quoted_text",
            )
        },
        "activities": json.loads(row["activities"]),
    }


def run_state(project):
    return "archived" if project["archived_at"] else project["run_state"]


def feed(pid, cursor, limit):
    with store.database() as db:
        p = store.load(db, pid)
        rows = db.execute(
            """SELECT * FROM project_messages
            WHERE project_id=? AND slot_id='' AND id<? ORDER BY id DESC LIMIT ?""",
            (pid, cursor or 2**63 - 1, limit + 1),
        ).fetchall()
        return dict(
            project_id=pid,
            thread_id=p["anchor_thread_id"],
            run_state=run_state(p),
            messages=[message(r) for r in reversed(rows[:limit])],
            next_cursor=str(rows[limit - 1]["id"]) if len(rows) > limit else None,
        )


def enqueue(db, pid, sid, rid, text, mode, reply_to=None):
    quoted_role = quoted_text = None
    if reply_to is not None:
        source = db.execute(
            "SELECT role,text FROM project_messages WHERE id=? AND project_id=? AND slot_id=?",
            (reply_to, pid, sid),
        ).fetchone()
        require(source, "引用消息不属于当前会话")
        quoted_role, quoted_text = source
    return db.execute(
        """INSERT INTO project_messages
        (project_id,slot_id,request_id,role,text,status,created_at,mode,reply_to,quoted_role,quoted_text)
        VALUES(?,?,?,'user',?,'queued',?,?,?,?,?) RETURNING *""",
        (
            pid,
            sid,
            rid,
            redact_secrets(text),
            store.now(),
            mode,
            reply_to,
            quoted_role,
            quoted_text,
        ),
    ).fetchone()


def batch_message_status(pid, request_ids):
    """Check existing anchor messages across base_request_id and all prior retry attempts."""
    with store.database() as db:
        project = store.load(db, pid)
        if project["archived_at"]:
            return "archived"
        ids = [rid for rid in request_ids if isinstance(rid, str) and rid]
        if not ids:
            return None
        placeholders = ",".join("?" for _ in ids)
        rows = db.execute(
            f"""SELECT status FROM project_messages
                WHERE project_id=? AND slot_id='' AND role='user' AND request_id IN ({placeholders})
                ORDER BY id DESC""",
            (pid, *ids),
        ).fetchall()
        statuses = [row["status"] for row in rows]
        if "done" in statuses:
            return "done"
        if any(st in ("queued", "running") for st in statuses):
            return "running"
        return statuses[0] if statuses else None


def enqueue_message(pid, sid, body):
    with store.database(True) as db:
        project = store.load(db, pid)
        slot = store.slot_for(project, sid) if sid else None
        row = db.execute(
            """SELECT * FROM project_messages WHERE project_id=? AND
                         slot_id=? AND request_id=? AND role='user'""",
            (pid, sid, body.request_id),
        ).fetchone()
        duplicate = row is not None
        if duplicate:
            require(
                row["text"] == redact_secrets(body.text)
                and row["reply_to"] == body.reply_to
                and row["mode"] == (body.mode or ("steer" if sid else "queue")),
                "请求编号已用于其他消息", 409,
            )
        if not duplicate:
            require(not project["archived_at"], "请先恢复项目", 409)
            if slot:
                require(slot["stage"] not in store.CLOSED, "槽位已关闭", 409)
                slot.update(stage="running", activity="running", updated_at=store.now())
                check_writers(project["slots"], project["repo_path"])
                # The steer itself advances the optimistic lock, not the brief.
                if slot.get("_brief_revision") == project["state"]["revision"]:
                    slot["_brief_revision"] += 1
                project["state"]["revision"] += 1
            else:
                project["run_state"] = "running"
            row = enqueue(
                db,
                pid,
                sid,
                body.request_id,
                body.text,
                body.mode or ("steer" if sid else "queue"),
                body.reply_to,
            )
            store.save(db, project)
    if not duplicate:
        store.publish(project, sid)
    extra = dict(slot=store.view(slot)) if slot else dict(run_state=run_state(project))
    return dict(ok=True, deduplicated=duplicate, message=message(row), **extra)


def dispatch(pid, body):
    # A checkout can take seconds. Recheck the revision after preparation so
    # other conversations can still commit to the gateway database meanwhile.
    project = store.read(pid)
    store.check_revision(project, body.expected_revision)
    require(not project["archived_at"], "请先恢复项目", 409)
    with store.ref_lock(project), ExitStack() as cleanup:
        resolved = {s["slot_id"] for s in project["slots"] if s["stage"] != "retired"}
        new = []
        for spec in body.slots:
            slot = store.new_slot(project, spec)
            new.append(slot)
            project["slots"].append(slot)
        pending = {s["slot_id"]: set(s["_depends"]) for s in new}
        while pending:
            ready = {k for k, deps in pending.items() if deps <= resolved}
            require(ready, "槽位依赖不存在或存在循环")
            resolved.update(ready)
            for sid in ready:
                del pending[sid]
        check_writers(project["slots"], project["repo_path"])
        for slot in new:
            git.prepare(project, slot, cleanup)
        with store.editing(pid, body.expected_revision) as (db, project):
            project["slots"].extend(new)
            check_writers(project["slots"], project["repo_path"])
            for spec in body.slots:
                enqueue(db, pid, spec.slot_id, str(uuid4()), spec.task, "queue")
        cleanup.pop_all()
    store.report_branches(project, new)
    return store.detail(project)


@contextmanager
def claim_transaction(sid):
    updated = []
    with store.database(True) as db:
        yield db, updated
    for project in updated:
        store.publish(project, sid)


def has_queued(pid, sid):
    with store.database() as db:
        return bool(
            db.execute(
                """SELECT 1 FROM project_messages WHERE project_id=? AND slot_id=?
                            AND status='queued' LIMIT 1""",
                (pid, sid),
            ).fetchone()
        )


def claim(pid, sid):
    with claim_transaction(sid) as (db, updated):
        row = db.execute(
            """SELECT * FROM project_messages WHERE project_id=? AND slot_id=?
                          AND role='user' AND status='queued' ORDER BY id LIMIT 1""",
            (pid, sid),
        ).fetchone()
        if not row:
            return None
        p = store.load(db, pid)
        slot = store.slot_for(p, sid) if sid else None
        if slot:
            if slot["stage"] in store.CLOSED:
                return None
            deps = [store.slot_for(p, k) for k in slot["_depends"]]
            if any(
                s["stage"] not in ("accepted", "integrated")
                and (s["activity"] != "quiescent" or s["receipt_status"] != "done")
                for s in deps
            ):
                if slot["activity"] != "waiting":
                    slot.update(
                        activity="waiting", stage="waiting", updated_at=store.now()
                    )
                    store.save(db, p)
                    updated.append(p)
                return None
            if slot["activity"] != "running":
                slot.update(activity="running", stage="running", updated_at=store.now())
                store.save(db, p)
                updated.append(p)
        db.execute(
            "UPDATE project_messages SET status='running' WHERE id=?", (row["id"],)
        )
        mid = db.execute(
            """INSERT INTO project_messages
           (project_id,slot_id,request_id,role,text,status,created_at,mode)
           VALUES(?,?,?,'assistant','','running',?,?)""",
            (pid, sid, row["request_id"], store.now(), row["mode"]),
        ).lastrowid
        history = db.execute(
            """SELECT role,text AS content FROM project_messages
              WHERE project_id=? AND slot_id=? AND status='done' ORDER BY id DESC LIMIT 12""",
            (pid, sid),
        ).fetchall()
        steer = db.execute(
            """SELECT 1 FROM project_messages WHERE project_id=? AND slot_id=?
            AND status='queued' AND mode='steer' LIMIT 1""",
            (pid, sid),
        ).fetchone()
        return p, slot, row, mid, [dict(r) for r in reversed(history)], bool(steer)


def save_thread(pid, sid, thread):
    if not thread or not isinstance(thread, str) or redact_secrets(thread) != thread:
        return
    with store.database(True) as db:
        p = store.load(db, pid)
        target = store.slot_for(p, sid) if sid else p
        key = "thread_id" if sid else "anchor_thread_id"
        if target[key]:
            return
        target[key] = thread
        store.save(db, p)
    store.publish(p, sid)


def finish(pid, sid, rid, status, text, activities, brief_revision):
    if sid:
        snapshot = store.read(pid)
        info = store.workspace_state(snapshot, store.slot_for(snapshot, sid))
        receipt = briefs.parse_receipt(text)
        if status != "done":
            receipt["receipt_status"] = "failed"
    with store.database(True) as db:
        p = store.load(db, pid)
        db.execute(
            """UPDATE project_messages SET status=?,
          text=CASE WHEN role='assistant' THEN ? ELSE text END,
          activities=CASE WHEN role='assistant' THEN ? ELSE activities END
          WHERE project_id=? AND slot_id=? AND request_id=?""",
            (status, text, json.dumps(activities), pid, sid, rid),
        )
        more = db.execute(
            """SELECT 1 FROM project_messages WHERE project_id=? AND slot_id=?
                             AND status='queued'""",
            (pid, sid),
        ).fetchone()
        if sid:
            slot = store.slot_for(p, sid)
            result = receipt["receipt_status"]
            activity = {"done": "quiescent", "failed": "failed"}.get(result, "waiting")
            stage = {"blocked": "blocked", "escalate": "escalated"}.get(
                result, "quiescent"
            )
            if status == "done" and brief_revision == p["state"]["revision"]:
                slot["_brief_revision"] = brief_revision + 1
            slot.update(
                info,
                **receipt,
                activity="running" if more else activity,
                stage="running" if more else stage,
                updated_at=store.now(),
            )
            p["state"]["revision"] += 1
        elif not more:
            p["run_state"] = "idle"
        store.save(db, p)
    store.publish(p, sid)
    if not sid or more or result != "done":
        return []
    return [
        s["slot_id"]
        for s in p["slots"]
        if sid in s["_depends"] and s["activity"] == "waiting"
    ]


# Keep partial markers too: the runner may split "sk-" after just "s".
_LABELS = (
    "api_key api-key apikey password passwd passphrase secret token cookie "
    "access_key access-key accesskey private_key private-key privatekey 密码 口令 "
    "验证码 授权码 设备码"
).split() + ["api key"]
_LABELS.extend(
    name + sep + "code"
    for name in ("auth", "device", "user", "verification")
    for sep in ("_", "-", " ", "")
)
_URL_SCHEMES = (
    "http https ftp postgres postgresql mysql redis mongodb mongodb+srv amqp ssh"
).split()
_TOKENS = (
    "sk- ghp_ gho_ ghs_ ghu_ ghr_ github_pat_ glpat- akia asia "
    "xoxb- xoxa- xoxp- xoxr- xoxs- eyj"
).split()
_MARKERS = [
    *_TOKENS, *_LABELS, "bearer ", "basic ", "authorization:",
    *(scheme + "://" for scheme in _URL_SCHEMES),
]
_MAX_MARKER = max(map(len, _MARKERS))
_PARTIAL_MARKER = re.compile(
    r"(?i)(?<![a-z0-9])(?:"
    + "|".join(sorted({re.escape(m[:i]) for m in _MARKERS for i in range(1, len(m))}))
    + r")\Z"
)
_CREDENTIAL_TAIL = re.compile(
    rf"""(?ix)(?<![a-z0-9])
    (?:
        (?:{"|".join(_TOKENS)}|(?:bearer|basic)[ \t]+)
        [a-z0-9._~+/=-]*
        |(?:--[a-z][a-z0-9_-]*|{"|".join(map(re.escape, _LABELS))})
         ["'\x60]?(?:(?:[ \t]*[:=：是为][ \t]*|[ \t]+)
         ["'\x60]?[a-z0-9._~+/=!@\#$%^&*-]*(?::[0-9]*[a-z]*)?)?
        |authorization["'\x60]?[ \t]*[:=][^\r\n]*
        |(?:{"|".join(map(re.escape, _URL_SCHEMES))})://[^/\s]*
    )\Z"""
)
_PEM_START = "-----BEGIN "
_PUNCTUATION = re.compile(r"[，。！？、：；,.!?:;\r\n]")


def _safe_prefix(text):
    start = text.find(_PEM_START)
    if start < 0:
        start = len(text)
        for size in range(min(len(text), len(_PEM_START) - 1), 0, -1):
            if text.endswith(_PEM_START[:size]):
                start -= size
                break
    if match := _CREDENTIAL_TAIL.search(text, 0, start):
        start = match.start()
    if match := _PARTIAL_MARKER.search(text, max(0, start - _MAX_MARKER), start):
        start = match.start()
    return start


class Conversation:
    def __init__(self, pid, sid, executor):
        self.pid, self.sid = pid, sid
        self.executor = executor
        self.wake = asyncio.Event()
        self.steer = asyncio.Event()
        self.cancel = asyncio.Event()
        self.active = False
        self.pending_result = None

    def emit(self, kind, **extra):
        host.ctx.publish_event(
            "project_" + kind,
            dict(
                project_id=self.pid,
                slot_id=self.sid or None,
                message_id=self.mid,
                request_id=self.row["request_id"],
                **extra,
            ),
            droppable=kind == "message_delta",
        )

    async def next_turn(self):
        if self.active or self.cancel.is_set():
            return None
        if self.pending_result is not None:
            # A native runner can request another turn before returning.
            # Only seal this one early if there really is a successor.
            if not await asyncio.to_thread(has_queued, self.pid, self.sid):
                return None
            await self.finalize(*self.pending_result)
        self.steer.clear()
        claimed = await asyncio.to_thread(claim, self.pid, self.sid)
        if not claimed:
            return None
        self.project, self.slot, self.row, self.mid, self.history, pending_steer = (
            claimed
        )
        self.active = True
        self.seq, self.buffer, self.sent, self.activities = 0, "", "", []
        if pending_steer:
            self.steer.set()
        self.emit("turn_started")
        if self.slot and self.slot["continuity"] == "clean":
            self.history = []
        self.prompt = briefs.prompt(self.project, self.slot, self.row)
        return PendingMessage(self.row["id"], self.prompt, self.row["mode"])

    async def session(self, thread):
        await asyncio.to_thread(save_thread, self.pid, self.sid, thread)

    async def step(self, step):
        if self.active:
            activities.record(self.activities, step)
            self.seq += 1
            self.emit(
                "message_delta", seq=self.seq, delta="", activities=self.activities.copy()
            )

    async def progress(self, title):
        await self.step(dict(kind="progress", title=title))

    def flush(self, data):
        if data:
            self.seq += 1
            self.sent += data
            self.emit("message_delta", seq=self.seq, delta=data)

    async def delta(self, chunk):
        if not self.active:
            return
        self.buffer += chunk
        split = _safe_prefix(self.buffer)
        if split >= 8 or _PUNCTUATION.search(self.buffer, 0, split):
            prefix, self.buffer = self.buffer[:split], self.buffer[split:]
            # If "service" was already sent, the leading separator in
            # "_token=..." would prevent the field detector from matching.
            offset = 1 if re.match(r"[_-](?=[a-zA-Z])", prefix) else 0
            self.flush(prefix[:offset] + redact_secrets(prefix[offset:]))

    async def complete(self, uid, text, status):
        if not self.active or uid != self.row["id"]:
            return
        # Adapters signal a boundary before runners validate the final output.
        # Never expose a successful receipt or wake dependents provisionally.
        self.pending_result = (text, status)
        self.active = False

    async def finalize(self, text, status):
        text = redact_secrets(text or self.sent + self.buffer)
        if text.startswith(self.sent):
            self.flush(text[len(self.sent) :])
        waiting = await asyncio.to_thread(
            finish,
            self.pid,
            self.sid,
            self.row["request_id"],
            status,
            text,
            self.activities,
            self.project["state"]["revision"],
        )
        self.pending_result = None
        self.active = False
        self.emit("turn_done", status=status)
        if not self.sid:
            settle_project_batch(self.pid, self.row["request_id"], status)
            if status == "done" and text:
                urls = list(dict.fromkeys(_ISSUE_URL_RE.findall(text)))
                if urls:
                    host.ctx.emit_domain_event(
                        "dev_projects.watch_requested",
                        {"target_id": "project:" + self.pid, "urls": urls[:10], "mode": "auto"},
                    )
        for sid in waiting:
            if not self.cancel.is_set():
                start(self.pid, sid, self.executor)

    async def execute(self):
        p, s = self.project, self.slot
        if not s and p.get("_source_dir"):
            if not p.get("anchor_thread_id") or p.get("anchor_provider") != "codex":
                await self.finalize("原主会话通道不可用，未发送。", "failed")
                return
            bridged = await desktop_bridge.send_anchor_turn(
                p, self.row, self.cancel, self.delta, self.step
            )
            if bridged is not None:
                if bridged.error:
                    await self.finalize(bridged.error, "failed")
                elif self.active:
                    await self.finalize(bridged.text, "done")
                    await asyncio.to_thread(codex_sync.sync, self.pid, anchor_only=True)
                return
            # None is a pre-delivery result only. Resume the bound Codex
            # session below with require_session=True; never create a new one.
        workdir = await asyncio.to_thread(git.workdir, p, s)
        thread = s["thread_id"] if s else p["anchor_thread_id"]
        readonly = not s or s["read_only"]
        prompt = self.prompt
        task = dict(
            title=(self.sid if s["continuity"] == "clean" else s["handle"])
            if s
            else p["title"],
            prompt=prompt,
            workdir=str(workdir),
            main=not s,
            auxiliary=readonly,
            target_provider=s["provider"] if s else p["anchor_provider"],
            target_model=s["model"] if s else p["anchor_model"],
            task_mode=s["task_mode"] if s else "review",
            target_effort=(s.get("effort") or "") if s else "",
            native_session_id=thread,
            require_session=bool(thread),
            _history_messages=self.history,
        )
        if thread or self.history:
            task["_followup_prompt"] = prompt
        context = [*self.history, {"role": "user", "content": prompt}]
        control = TurnControl(self.steer, self.next_turn, self.complete, self.row["id"])
        result = await self.executor(
            task,
            context,
            self.progress,
            self.cancel,
            on_session=self.session,
            on_delta=self.delta,
            on_step=self.step,
            control=control,
        )
        if native := result.meta.get("native_session_id") or result.meta.get(
            "thread_id"
        ):
            await self.session(native)
        if result.error:
            await self.finalize(result.error, "failed")
        elif self.pending_result is not None:
            await self.finalize(*self.pending_result)
        elif self.active:
            await self.finalize(result.text, "done")

    async def run(self):
        try:
            while True:
                self.wake.clear()
                if not await self.next_turn():
                    if self.wake.is_set():
                        continue
                    return
                try:
                    await self.execute()
                except Exception:
                    logger.warning("Project turn failed for %s", self.pid)
                    if self.active or self.pending_result is not None:
                        await self.finalize("会话执行失败", "failed")
        finally:
            _workers.pop((self.pid, self.sid), None)


def start(pid, sid, executor=None, steer=False):
    key = pid, sid
    if worker := _workers.get(key):
        worker.wake.set()
        if steer:
            worker.steer.set()
        return
    worker = _workers[key] = Conversation(
        pid, sid, executor or host.ctx.runtime.run_turn
    )
    worker.task = asyncio.create_task(worker.run())


def resume_waiting(room, executor):
    for slot in room["slots"]:
        if slot["stage"] == "waiting":
            start(room["summary"]["id"], slot["slot_id"], executor)


def recover():
    # On single-gateway restart never replay a turn that may have performed work.
    with store.database(True) as db:
        stale = db.execute("""SELECT DISTINCT project_id,slot_id FROM project_messages
                           WHERE status='running'""").fetchall()
        db.execute("UPDATE project_messages SET status='failed' WHERE status='running'")
        queued = {
            tuple(r)
            for r in db.execute("""SELECT DISTINCT project_id,slot_id
                                               FROM project_messages WHERE status='queued'""")
        }
        for pid, sid in stale:
            if (pid, sid) in queued:
                continue
            p = store.load(db, pid)
            if sid:
                p["state"]["revision"] += 1
                store.slot_for(p, sid).update(
                    stage="quiescent", activity="failed", receipt_status="failed"
                )
            else:
                p["run_state"] = "idle"
            store.save(db, p)
        return queued


@asynccontextmanager
async def lifespan():
    for pid, sid in await asyncio.to_thread(recover):
        start(pid, sid)
    try:
        yield
    finally:
        # Let adapters shut down their native subprocesses before providers exit.
        native = [task for task, _ in _thread_workers.values()]
        for task in native:
            task.cancel()
        if native:
            await asyncio.gather(*native, return_exceptions=True)
        workers = list(_workers.values())
        for worker in workers:
            worker.cancel.set()
        if workers:
            tasks = [worker.task for worker in workers]
            _, pending = await asyncio.wait(tasks, timeout=3)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # Interrupted turns must not look live to the next gateway.
            await asyncio.to_thread(recover)
