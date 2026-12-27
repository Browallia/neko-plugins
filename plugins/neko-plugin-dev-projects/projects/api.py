"""Both the workbench and Neko operate on the same documents and inboxes."""

import asyncio
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute

from . import codex_history, desktop, forge, host, models, runtime, store, workdirs


class ProjectRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validated(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                # FastAPI's standard validation response echoes submitted secrets.
                raise HTTPException(422, "项目请求参数无效") from exc

        return validated


router = APIRouter(prefix="/projects", route_class=ProjectRoute)


@router.get("")
def projects(include_archived: bool = True):
    return {"items": [store.list_item(p) for p in store.projects(include_archived, with_watches=True)]}


@router.post("", status_code=201)
async def create(body: models.Create):
    return await runtime.create(body)


@router.get("/desktop-sidebar")
def sidebar():
    return {"hidden_thread_ids": []}


@router.get("/desktop-models")
def desktop_models():
    return desktop.catalog()


@router.post("/desktop-threads")
def desktop_create(body: desktop.NewThread):
    return desktop.create(body)


@router.get("/desktop-threads")
def desktop_list():
    return {"threads": desktop.threads()}


@router.get("/desktop-threads/{thread_id}")
def desktop_read(thread_id: str):
    return desktop.read(thread_id)


@router.post("/desktop-turns")
def desktop_turn(body: desktop.NewTurn):
    turn = desktop.begin(body)
    return StreamingResponse(
        desktop.stream(body, turn), media_type="application/x-ndjson"
    )


def detail(project_id: str):
    return store.detail(store.read(project_id))


def linked_history(pid, sid, before=None):
    sid = codex_history.identifier(sid)
    if sid not in store.read(pid)["codex_sessions"]:
        raise HTTPException(403, "请先在项目中关联这条 Codex 会话")
    result = codex_history.read(sid, before)
    if sid not in store.read(pid)["codex_sessions"]:
        raise HTTPException(403, "这条会话已解除关联")
    return result


@router.get("/{project_id}")
def room(project_id: str, workdir: str | None = None, codex_session_id: str | None = None,
         before: int | None = None):
    if codex_session_id is not None:
        return linked_history(project_id, codex_session_id, before)
    if workdir is not None:
        return workdirs.inspect(project_id, workdir)
    # Live observations are UI-only. They never revise the document or wake the owner.
    with host.database() as db:
        row = store.load(db, project_id)
        queued = db.execute("""SELECT COUNT(*) FROM project_messages
            WHERE project_id=? AND status='queued'""", (project_id,)).fetchone()[0]
        active = runtime.activity(project_id) if row["status"] == "running" else None
        if active and not db.execute(
            "SELECT 1 FROM project_messages WHERE project_id=? AND id=? AND status='running'",
            (project_id, active["message_id"]),
        ).fetchone():
            active = None
    monitor = forge.projection(row)
    return dict(store.detail(store.snapshot(row)), monitoring=monitor, watch_status=store.watch_status(monitor),
                queued=queued, active=active)


@router.patch("/{project_id}")
async def update(project_id: str, body: models.Update):
    return await runtime.update(project_id, body)


@router.get("/{project_id}/messages")
def messages(project_id: str, before: int | None = None, after: int = 0):
    return store.message_page(project_id, before, after)


@router.post("/{project_id}/messages/{message_id}/stop")
async def stop(project_id: str, message_id: int):
    # Cancellation and worker activation run on the same event loop.
    return runtime.stop_reply(project_id, message_id)


@router.post("/{project_id}/messages")
async def message(project_id: str, body: models.Send):
    return await runtime.send(project_id, body.request_id, "user", body.text)


@router.get("/{project_id}/external-watches")
def external_watches(project_id: str):
    return {"ok": True, "watches": forge.watches(project_id)}


_watch_receipts = {}


def confirm_watch(pid, data):
    waiter = _watch_receipts.get((pid, data.get("request_id")))
    if waiter and not waiter.done() and isinstance(data.get("result"), dict):
        waiter.set_result(data["result"])


async def watch(pid, body, remove=False):
    project = await asyncio.to_thread(store.read, pid)
    if project["status"] == "archived":
        raise HTTPException(409, "项目已归档")
    request_id = uuid4().hex
    data = dict(target_id="project:" + pid, urls=body.urls, request_id=request_id)
    if not remove:
        data.update(mode="explicit", follow_mode=body.mode, when=body.when)
    event = "dev_projects.unwatch_requested" if remove else "dev_projects.watch_requested"
    key = (pid, request_id)
    waiter = _watch_receipts[key] = asyncio.get_running_loop().create_future()
    try:
        if not host.ctx.emit_domain_event(event, data):
            raise HTTPException(503, "Git 协作插件未接收请求，请检查插件状态")
        try:
            return await asyncio.wait_for(waiter, timeout=20)
        except TimeoutError:
            return {"ok": False, "skipped": "pending", "status": "pending", "error": "已提交，尚未确认。可在项目中查看结果。"}
    finally:
        _watch_receipts.pop(key, None)


@router.post("/{project_id}/watch-external")
async def watch_external(project_id: str, body: models.WatchExternal):
    return await watch(project_id, body)


@router.post("/{project_id}/unwatch-external")
async def unwatch_external(project_id: str, body: models.ExternalUrls):
    return await watch(project_id, body, remove=True)


def authorize(caller, name, pid):
    owner = caller not in (None, "main")
    if owner and (
        name not in {"inspect_project", "update_project", "follow_git"}
        or not isinstance(pid, str)
        or caller != f"{host.ctx.plugin_id}/{pid}"
    ):
        raise HTTPException(403, "负责人只能查看和更新自己的项目")
    return owner


async def command(name, args):
    pid = args.pop("project_id", None)
    owner = authorize(host.ctx.runtime.caller_owner(), name, pid)
    if name == "read_codex_session":
        sid = args.pop("codex_session_id")
        before = args.pop("before", None)
        revision = args.pop("expected_revision", None)
        if args or (pid is None) != (revision is None) or (pid is not None and before is not None):
            raise HTTPException(422, "只读时仅提供会话 ID 和可选的分页位置，关联时请同时提供项目和版本")
        result = await asyncio.to_thread(codex_history.read, sid, before)
        if pid is not None:
            project = await asyncio.to_thread(store.read, pid)
            links = project["codex_sessions"]
            if result["codex_session_id"] not in links:
                project = await runtime.update(pid, models.Update(
                    expected_revision=revision, codex_sessions=[*links, result["codex_session_id"]]
                ))
            result.update(project_id=pid, revision=project["revision"], linked=True)
        return result
    if name == "follow_project":
        return await asyncio.to_thread(store.follow, pid, **args)
    if name == "create_project" and pid is None:
        return await runtime.create(models.Create(**args), "neko")
    if name == "list_projects" and pid is None and set(args) <= {"include_archived"}:
        if not isinstance(args.get("include_archived", True), bool):
            raise ValueError
        listing = await asyncio.to_thread(projects, **args)
        return {"items": [store.summary(item) for item in listing["items"]]}
    if not isinstance(pid, str) or not pid:
        raise ValueError
    if name == "follow_git":
        if not owner:
            raise HTTPException(403, "仅项目负责人可使用本项目的关注工具")
        action = args.pop("action")
        if action == "list" and not args:
            return await asyncio.to_thread(external_watches, pid)
        if action not in {"add", "remove"}:
            raise ValueError
        body = models.WatchExternal(**args) if action == "add" else models.ExternalUrls(**args)
        return await watch(pid, body, remove=action == "remove")
    if name == "inspect_project" and "codex_session_id" in args and set(args) <= {"codex_session_id", "before"}:
        return await asyncio.to_thread(linked_history, pid, args["codex_session_id"], args.get("before"))
    if name == "inspect_project" and set(args) == {"workdir"}:
        return await asyncio.to_thread(workdirs.inspect, pid, args["workdir"])
    if name == "inspect_project" and not args:
        project = await asyncio.to_thread(detail, pid)
        tasks = project["tasks"]
        if not project.get("stale"):
            project["task_count"] = len(tasks)
        project["tasks"] = [
            {
                key: task[key]
                for key in ("id", "title", "status", "delivery_status", "attempt")
                if key in task
            }
            for task in tasks[:20]
        ]
        def watch_summary():
            with host.database() as db:
                return forge.projection(store.load(db, pid))

        tracking = await asyncio.to_thread(watch_summary)
        project["watch_count"] = tracking["total"]
        project["watch_status"] = store.watch_status(tracking)
        if tracking["total"] and tracking.get("automatic") is False:
            project["notice"] = "Git 后台检查已关闭，需要手动检查动态。"
        project["watches"] = tracking["items"][:10]
        return project
    if name == "send_project_message":
        body = models.Send(**args)
        return await runtime.send(pid, body.request_id, "neko", body.text)
    if name == "control_project" and set(args) == {"expected_revision", "action"}:
        return await runtime.update(pid, models.Update(**args))
    if name == "update_project" and not {"action", "codex_sessions"}.intersection(args):
        return await runtime.update(pid, models.Update(**args), owner=owner)
    raise ValueError
