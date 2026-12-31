"""Both the workbench and Neko operate on the same documents and inboxes."""

import asyncio
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute

from . import (
    codex_history,
    desktop,
    forge,
    host,
    models,
    owner_routes,
    runtime,
    store,
    turns,
    workdirs,
)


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
    return {"items": [store.list_item(p) for p in store.projects(include_archived, with_watches=True)],
            "session_picker": host.supports("codex_session_choices")}


@router.post("", status_code=201)
async def create(body: models.Create):
    return await runtime.create(body)


def choices(**kwargs):
    import sqlite3

    if not host.supports("codex_session_choices"):
        raise HTTPException(403, "请更新 Neko 后再选择会话，或粘贴会话链接")
    try:
        return host.ctx.runtime.codex_session_choices(**kwargs)
    except PermissionError as exc:
        raise HTTPException(403, "请在工作台中选择已授权的本机会话") from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "暂时读不到本机 Codex 目录，请检查服务权限或粘贴会话链接") from exc


@router.post("/session-choices")
def session_choices(body: models.SessionChoice):
    roots = ()
    if body.project_id:
        project = store.read(body.project_id)
        store.check_codex_project(project)
        roots = project["workdirs"]
        if not roots:
            return {"items": [], "next_offset": None}
    items = choices(query=body.query, workdirs=roots, offset=body.offset, preview=body.preview)
    if body.preview:
        if not items["items"]:
            raise HTTPException(404, "会话已归档或不可用")
        return codex_history.read(body.preview)
    return items


@router.post("/from-session", status_code=201)
async def from_session(body: models.FromSession):
    if not (await asyncio.to_thread(choices, preview=body.session_id))["items"]:
        raise HTTPException(404, "会话已归档或不可用")
    await asyncio.to_thread(codex_history.read, body.session_id)
    return await runtime.create(body)


@router.get("/owner-models")
def owner_models():
    return owner_routes.catalog(owner_routes.directory())


@router.get("/{project_id}/owner-route")
def owner_route(project_id: str):
    return owner_routes.describe(store.read_preference(project_id))


@router.patch("/{project_id}/owner-route")
def set_owner_route(project_id: str, body: models.OwnerRouteChange):
    if store.read_preference(project_id)["revision"] != body.expected_revision:
        raise HTTPException(409, "模型设置已更改，请刷新后重试")
    if body.route:
        owner_routes.resolve_override(body.route.model_dump(exclude_none=True), owner_routes.directory())
    return owner_routes.describe(store.save_preference(project_id, body))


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
    project = store.read(pid)
    store.check_codex_project(project)
    if sid not in project["codex_sessions"]:
        raise HTTPException(403, "请先在项目中关联这条 Codex 会话")
    result = codex_history.read(sid, before)
    current = store.read(pid)
    store.check_codex_project(current)
    if current["status"] != project["status"]:
        raise HTTPException(409, "项目状态已变更，请刷新后重试")
    if sid not in current["codex_sessions"]:
        raise HTTPException(403, "这条会话已解除关联")
    return result


def material_page(pid, section, offset):
    if section == "watches" and type(offset) is int and offset >= 0:
        with host.database() as db:
            row = store.load(db, pid)
            snapshot = forge.projection(row)
        items = snapshot["items"]
        page = items[offset:offset + 10]
        end = offset + len(page)
        return dict(section=section, revision=row["revision"], watches=page, total=snapshot["total"],
                    truncated=len(items) < snapshot["total"], next_offset=end if end < len(items) else None)
    if section not in ("document", "tracks", "criteria") or type(offset) is not int or offset < 0:
        raise HTTPException(422, "请指定文档、工作线或验收标准，并使用有效的起始位置")
    project = detail(pid) if section == "criteria" else store.read(pid)
    text = project[section] if section == "document" else store.encode(project[section])
    page = text[offset:offset + 4000]
    return dict(section=section, revision=project["revision"], content=page,
                next_offset=offset + len(page) if offset + len(page) < len(text) else None,
                stale=project.get("stale", False))


@router.post("/archive")
async def batch_archive(body: models.BatchArchive):
    return await runtime.batch_archive(body)


@router.get("/{project_id}")
def room(project_id: str, workdir: str | None = None, codex_session_id: str | None = None,
         before: int | None = None, section: str | None = None, offset: int | None = None):
    if section is not None or offset is not None:
        if any(v is not None for v in (workdir, codex_session_id, before)):
            raise HTTPException(422, "分段查阅不能与目录或会话查询一起使用")
        return material_page(project_id, section, offset or 0)
    if codex_session_id is not None:
        return linked_history(project_id, codex_session_id, before)
    if workdir is not None:
        return workdirs.inspect(project_id, workdir)
    # Live observations are UI-only. They never revise the document or wake the owner.
    with host.database() as db:
        row = store.load(db, project_id)
        queued = db.execute("""SELECT COUNT(*) FROM project_messages
            WHERE project_id=? AND status='queued'""", (project_id,)).fetchone()[0]
        budget_paused = row["status"] == "paused" and bool(db.execute("""SELECT 1 FROM project_messages
            WHERE project_id=? AND status='queued' AND owner_route->>'budget_blocked'=1 LIMIT 1""",
            (project_id,)).fetchone())
        active = runtime.activity(project_id) if row["status"] == "running" else None
        if active and not active.get("message_id"):
            active = None
        if active and not db.execute(
            "SELECT 1 FROM project_messages WHERE project_id=? AND id=? AND status='running'",
            (project_id, active["message_id"]),
        ).fetchone():
            active = None
    monitor = forge.projection(row)
    project = store.detail(store.snapshot(row))
    checks = turns.checks(project_id, project) if row["status"] != "archived" else []
    if project["codex_sessions"]:
        try:
            host.ctx.runtime.codex_history_home()
        except PermissionError:
            project["codex_access_denied"] = True
    return dict(project, monitoring=monitor, watch_status=store.watch_status(monitor),
                queued=queued, active=active, checks=checks, budget_paused=budget_paused,
                session_picker=host.supports("codex_session_choices"))


@router.patch("/{project_id}")
async def update(project_id: str, body: models.Update):
    return await runtime.update(project_id, body)


@router.get("/{project_id}/messages")
def messages(project_id: str, before: int | None = None, after: int = 0):
    return store.message_page(project_id, before, after)


@router.post("/{project_id}/messages/{message_id}/review")
async def review_operation(project_id: str, message_id: int):
    await asyncio.to_thread(turns.review, project_id, message_id)
    return {"reviewed": True}


@router.post("/{project_id}/messages/{message_id}/stop")
async def stop(project_id: str, message_id: int):
    # Cancellation and worker activation run on the same event loop.
    return await runtime.stop_reply(project_id, message_id)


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


async def watch(pid, body, remove=False, *, continue_work=False):
    project = await asyncio.to_thread(store.read, pid)
    if project["status"] == "archived":
        raise HTTPException(409, "项目已归档")
    request_id = host.ctx.runtime.followup_request_id() if continue_work else uuid4().hex
    if not request_id:
        raise HTTPException(403, "请在确认关注时指定后续工作。")
    data = dict(target_id="project:" + pid, urls=body.urls, request_id=request_id)
    if not remove:
        data.update(mode="explicit", follow_mode=body.mode, when=body.when)
        if continue_work:
            data["stage_followup"] = True
    event = "dev_projects.unwatch_requested" if remove else "dev_projects.watch_requested"
    key = (pid, request_id)
    if key in _watch_receipts:
        return {"ok": False, "status": "pending", "error": "正在确认这次关注，请稍后查看。"}
    waiter = _watch_receipts[key] = asyncio.get_running_loop().create_future()
    try:
        with turns.transition:
            with host.database() as db:
                turns.guard(db, pid)
                state = store.load(db, pid)
                if state["status"] == "archived":
                    raise HTTPException(409, "项目已归档")
                if state["watch_reset"]:
                    runtime.request_sync()
                    raise HTTPException(409, "正在同步归档前的关注。请确认 Git 协作已升级并启用，稍后再试。")
            sent = host.ctx.emit_domain_event(event, data)
        if not sent:
            raise HTTPException(503, "Git 协作插件未接收请求，请检查插件状态")
        try:
            result = await asyncio.wait_for(waiter, timeout=20)
            if continue_work and result.get("ok") and result.get("_followup_request_id") != request_id:
                return {"ok": False, "error": "未确认后续工作，请检查 Git 协作插件版本。"}
            return result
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
        name not in {"inspect_project", "update_project", "follow_git", "read_codex_session", "link_codex_session"}
        or not isinstance(pid, str)
        or caller != f"{host.ctx.plugin_id}/{pid}"
    ):
        raise HTTPException(403, "负责人只能查看和更新自己的项目")
    return owner


def codex_command(name, pid, args, owner):
    legacy = name == "read_codex_session_legacy"
    if legacy and hasattr(host.ctx.runtime, "require_codex_session_access"):
        raise HTTPException(403, "请使用指定会话查阅或关联工具")
    linking = name == "link_codex_session" or (legacy and pid is not None)
    if linking and (not isinstance(pid, str) or not pid):
        raise HTTPException(422, "请指定要关联的项目")
    if not linking and not owner and pid is not None:
        raise HTTPException(422, "主会话查阅时无需指定项目")
    if legacy:
        if args.keys() - {"codex_session_id", "expected_revision", "before"}:
            raise HTTPException(422, "旧版会话工具参数无效")
        args["session_id"] = args.pop("codex_session_id")
    body = (models.LinkCodexSession if linking else models.ReadCodexSession)(**args)
    sid = body.session_id

    def check_access():
        authorize(host.ctx.runtime.caller_owner(), name, pid)
        if legacy:
            host.ctx.runtime.codex_history_home()
        else:
            codex_history.require_access(sid, "link" if linking else "read", pid)

    if linking:
        return store.link_codex_session(pid, sid, body.expected_revision, owner=owner, check_access=check_access)
    check_access()
    if owner:
        project = store.read(pid)
        store.check_codex_project(project, owner=True)
    page = codex_history.read(sid, body.before)
    if owner and store.read(pid)["status"] != project["status"]:
        raise HTTPException(409, "项目状态已变更，请刷新后重试")
    check_access()
    return page


async def command(name, args):
    pid = args.pop("project_id", None)
    if name == "follow_git_task":
        if args.get("action") != "add" or args.get("continue_work") is not True:
            raise ValueError
        name = "follow_git"
    owner = authorize(host.ctx.runtime.caller_owner(), name, pid)
    # Older hosts still expose owner tools while reviewing untrusted events.
    if owner and name in {"update_project", "follow_git"} and not host.ctx.runtime.caller_has_input():
        raise HTTPException(403, "这条动态没有关联用户交办，只能查看项目。")
    if name in {"read_codex_session", "link_codex_session", "read_codex_session_legacy"}:
        return await asyncio.to_thread(codex_command, name, pid, args, owner)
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
        if action not in {"add", "remove"}:
            raise ValueError
        resume = args.pop("continue_work", False)
        if resume and not getattr(host.ctx.runtime, "supports_followup_confirmation", False):
            raise HTTPException(409, "当前版本仅支持关注动态，请更新 Neko 后再安排后续任务。")
        if resume and action != "add":
            raise HTTPException(403, "请在交办工作时明确后续动作。")
        body = models.WatchExternal(**args) if action == "add" else models.ExternalUrls(**args)
        return await watch(pid, body, remove=action == "remove", continue_work=resume)
    if name == "inspect_project" and "codex_session_id" in args and set(args) <= {"codex_session_id", "before"}:
        return await asyncio.to_thread(linked_history, pid, args["codex_session_id"], args.get("before"))
    if name == "inspect_project" and set(args) == {"workdir"}:
        return await asyncio.to_thread(workdirs.inspect, pid, args["workdir"])
    if name == "inspect_project" and "section" in args and set(args) <= {"section", "offset"}:
        return await asyncio.to_thread(material_page, pid, args["section"], args.get("offset", 0))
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
