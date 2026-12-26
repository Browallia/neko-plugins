"""Project routes inherit the gateway's normal authentication dependencies."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute

from . import (
    briefs,
    codex_sync,
    desktop,
    desktop_bridge,
    git_workspace,
    host,
    models,
    runtime,
    store,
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
def projects(include_archived: bool = False):
    if host.ctx.config["codex_desktop_sync"]:
        codex_sync.auto_sync()
    return {"items": [store.summary(p) for p in store.projects(include_archived)]}


@router.post("", status_code=201)
def create(body: models.Create):
    return store.create(body)


@router.get("/desktop-sidebar")
def sidebar(sync: bool = False):
    if sync and host.ctx.config["codex_desktop_sync"]:
        codex_sync.auto_sync()
    return store.desktop_sidebar()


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
    return StreamingResponse(desktop.stream(body, turn), media_type="application/x-ndjson")


@router.get("/codex-candidates")
def candidates():
    return codex_sync.candidates()


@router.post("/codex-import")
def import_squads(body: models.CodexImport):
    return codex_sync.import_squads(body)


@router.post("/codex-sync")
def sync_squads(body: models.CodexSync | None = None):
    return {
        "ok": True,
        "synced_ids": codex_sync.sync_squads(body.squad_ids if body else None),
    }


@router.get("/by-thread/{thread_id}")
def by_thread(thread_id: str):
    return briefs.by_thread(thread_id)


@router.get("/{project_id}")
def detail(project_id: str, refresh: bool = True):
    if not refresh:
        return store.detail(store.read(project_id))
    return store.refresh(project_id)


@router.delete("/{project_id}")
def delete(project_id: str):
    return store.delete(project_id)


@router.patch("/{project_id}/state")
async def update(project_id: str, body: models.Update):
    room = await asyncio.to_thread(store.update, project_id, body)
    if body.accept_slots:
        runtime.resume_waiting(room, host.ctx.runtime.run_turn)
    return room


@router.post("/{project_id}/slots")
async def dispatch(project_id: str, body: models.Dispatch):
    room = await asyncio.to_thread(runtime.dispatch, project_id, body)
    for slot in body.slots:
        runtime.start(project_id, slot.slot_id, host.ctx.runtime.run_turn)
    return room


@router.post("/{project_id}/slots/{slot_id}/integrate")
async def integrate(project_id: str, slot_id: str, body: models.Integrate):
    result = await asyncio.to_thread(store.integrate, project_id, slot_id, body)
    runtime.resume_waiting(result["project"], host.ctx.runtime.run_turn)
    return result


def set_external_watches(project_id: str, watches: list[dict]) -> None:
    import json

    payload = json.dumps(list(watches)[:50], ensure_ascii=False)
    with store.database(True) as db:
        exists = db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone()
        if not exists:
            return
        db.execute(
            """INSERT INTO external_watches(project_id, watches_json, updated_at)
               VALUES(?, ?, ?)
               ON CONFLICT(project_id) DO UPDATE SET
                 watches_json=excluded.watches_json,
                 updated_at=excluded.updated_at""",
            (project_id, payload, store.now()),
        )


@router.get("/{project_id}/external-watches")
def external_watches(project_id: str):
    import json

    store.read(project_id)
    with store.database() as db:
        row = db.execute(
            "SELECT watches_json FROM external_watches WHERE project_id=?",
            (project_id,),
        ).fetchone()
    try:
        items = json.loads(row["watches_json"]) if row else []
    except ValueError:
        items = []
    return {"ok": True, "watches": items if isinstance(items, list) else []}


@router.post("/{project_id}/watch-external")
async def watch_external(project_id: str, body: models.WatchExternal):
    await asyncio.to_thread(store.read, project_id)
    scheduled = host.ctx.emit_domain_event(
        "dev_projects.watch_requested",
        {"target_id": "project:" + project_id, "mode": "explicit", **body.model_dump(exclude_none=True)},
    )
    return {"ok": True, "project_id": project_id, "urls": list(body.urls), "scheduled": scheduled}


@router.post("/{project_id}/unwatch-external")
async def unwatch_external(project_id: str, body: models.ExternalUrls):
    await asyncio.to_thread(store.read, project_id)
    scheduled = host.ctx.emit_domain_event(
        "dev_projects.unwatch_requested",
        {"target_id": "project:" + project_id, "urls": list(body.urls)},
    )
    return {"ok": True, "project_id": project_id, "urls": list(body.urls), "scheduled": scheduled}


@router.get("/{project_id}/slots/{slot_id}/diff")
def diff(project_id: str, slot_id: str, path: str):
    p = store.read(project_id)
    return git_workspace.diff(p, store.slot_for(p, slot_id), path)


@router.get("/{project_id}/messages")
def messages(
    project_id: str,
    cursor: Annotated[int, Query(gt=0, lt=2**63)] | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 12,
):
    codex_sync.sync(project_id)
    return runtime.feed(project_id, cursor, limit)


@router.get("/{project_id}/live")
async def live_status(project_id: str):
    project = await asyncio.to_thread(store.read, project_id)
    return await desktop_bridge.fetch_live_status(project)
async def send(project_id, slot_id, body):
    result = await asyncio.to_thread(runtime.enqueue_message, project_id, slot_id, body)
    if not result["deduplicated"]:
        runtime.start(
            project_id,
            slot_id,
            host.ctx.runtime.run_turn,
            steer=(body.mode or ("steer" if slot_id else "queue")) == "steer",
        )
    return result


@router.post("/{project_id}/messages")
async def message(project_id: str, body: models.Send):
    return await send(project_id, "", body)


@router.post("/{project_id}/slots/{slot_id}/steer")
async def steer(project_id: str, slot_id: str, body: models.Send):
    return await send(project_id, slot_id, body)
