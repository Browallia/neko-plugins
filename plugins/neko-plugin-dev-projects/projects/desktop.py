"""Authenticated desktop conversations. Engine session IDs stay inside the plugin."""

import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

from anyio import CancelScope
from fastapi import HTTPException

from backend.core import config
from backend.runtime import codex_catalog, runners
from backend.safety.secret_detector import redact_secrets

from . import host, store
from .models import Body, Name, Text


class NewThread(Body):
    model: Text
    cwd: str | None = None


class NewTurn(Body):
    thread_id: Name
    text: str
    model: Text | None = None
    effort: str | None = None


def _copilot_metadata(path_str: str) -> dict[str, dict]:
    try:
        data = json.loads(Path(path_str).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    out: dict[str, dict] = {}
    for item in data.get("models") or () if isinstance(data, dict) else ():
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        raw_name = item.get("display_name")
        name = (
            raw_name.replace("\u200b", "").strip()
            if isinstance(raw_name, str) and raw_name.strip()
            else slug
        )
        modalities = [
            m
            for m in (item.get("input_modalities") or ())
            if m in ("text", "image")
        ] or ["text"]
        default_effort = item.get("default_reasoning_level")
        out[slug] = {
            "display_name": f"Copilot · {name}",
            "description": item.get("description")
            if isinstance(item.get("description"), str)
            else "Codex · codex-copilot",
            "input_modalities": modalities,
            "default_effort": default_effort
            if isinstance(default_effort, str)
            else None,
        }
    return out


def catalog():
    routes = runners.available_routes().copy()
    provider = config.codex_provider()
    copilot_meta: dict[str, dict] = {}
    if provider and provider["name"] == "codex-copilot" and "codex" in routes:
        copilot = codex_catalog.provider_models(provider)
        routes["codex-copilot"] = list(copilot)
        copilot_meta = _copilot_metadata(provider["model_catalog_json"])
    else:
        provider = None
    # Native Codex is already advertised by app-server.
    routes.pop("codex", None)
    efforts = codex_catalog.all_supported_efforts(routes)
    if provider:
        efforts["codex-copilot"] = copilot
    models = [
        dict(
            id=f"neko/{engine}/{model}",
            efforts=efforts.get(engine, {}).get(model, ()),
            **(copilot_meta.get(model, {}) if engine == "codex-copilot" else {}),
        )
        for engine, choices in routes.items()
        for model in choices
    ]
    return {"models": models, "provider": provider}


def validate(model, effort=None):
    for entry in catalog()["models"]:
        if entry["id"] == model:
            if effort not in (None, "none") and effort not in entry["efforts"]:
                raise HTTPException(409, "推理强度不可用")
            return
    raise HTTPException(409, "桌面模型不可用")


def create(body):
    validate(body.model)
    workdir = Path(body.cwd or Path.home())
    if not workdir.is_absolute() or not workdir.is_dir():
        raise HTTPException(422, "工作目录无效")
    thread_id = "neko-" + str(uuid4())
    now = int(time.time())
    with store.database(True) as db:
        db.execute(
            """INSERT INTO desktop_threads(id,model,cwd,created_at,updated_at)
               VALUES(?,?,?,?,?)""",
            (thread_id, body.model, str(workdir), now, now),
        )
    return read(thread_id)


def _thread(db, thread_id):
    row = db.execute(
        "SELECT * FROM desktop_threads WHERE id=?", (thread_id,)
    ).fetchone()
    if not row:
        raise HTTPException(404, "找不到桌面会话")
    return dict(row)


def _public(row):
    return {k: row[k] for k in row.keys() if k != "session_id"}


def threads():
    with store.database() as db:
        return [
            _public(row)
            for row in db.execute(
                "SELECT * FROM desktop_threads ORDER BY updated_at DESC"
            )
        ]


def _turns(db, thread_id):
    return [
        dict(row)
        for row in db.execute(
            "SELECT * FROM desktop_turns WHERE thread_id=? ORDER BY rowid", (thread_id,)
        )
    ]


def read(thread_id):
    with store.database() as db:
        return {**_public(_thread(db, thread_id)), "turns": _turns(db, thread_id)}


def begin(body):
    if not body.text.strip():
        raise HTTPException(422, "消息不能为空")
    with store.database() as db:
        current = _thread(db, body.thread_id)
    model = body.model or current["model"]
    if model.split("/", 2)[:2] != current["model"].split("/", 2)[:2]:
        raise HTTPException(409, "请为其他引擎新建会话")
    validate(model, body.effort)
    prompt = redact_secrets(body.text)
    turn_id = str(uuid4())
    with store.database(True) as db:
        thread = _thread(db, body.thread_id)
        turns = _turns(db, body.thread_id)
        if turns and turns[-1]["status"] == "inProgress":
            raise HTTPException(409, "会话正在运行")
        db.execute(
            """INSERT INTO desktop_turns(id,thread_id,prompt,status)
               VALUES(?,?,?,'inProgress')""",
            (turn_id, body.thread_id, prompt),
        )
        db.execute(
            """UPDATE desktop_threads SET model=?,updated_at=?,
               preview=CASE WHEN preview='' THEN ? ELSE preview END WHERE id=?""",
            (model, int(time.time()), prompt[:120], body.thread_id),
        )
    return dict(thread, model=model, turns=turns, turn_id=turn_id)


def finish(turn, status, answer):
    with store.database(True) as db:
        db.execute(
            "UPDATE desktop_turns SET status=?,answer=? WHERE id=?",
            (status, answer, turn["turn_id"]),
        )
        db.execute(
            "UPDATE desktop_threads SET session_id=?,updated_at=? WHERE id=?",
            (turn["session_id"], int(time.time()), turn["id"]),
        )


def frame(**data):
    return json.dumps(data, ensure_ascii=False) + "\n"


async def stream(body, turn):
    _, engine, model = turn["model"].split("/", 2)
    history = [
        {"role": role, "content": row[key]}
        for row in turn["turns"]
        if row["status"] == "completed"
        for role, key in (("user", "prompt"), ("assistant", "answer"))
    ]
    prompt = body.text
    if (
        history
        and not turn["session_id"]
        and engine in ("agy", "claude", "codex-copilot")
    ):
        prompt = json.dumps(history, ensure_ascii=False) + "\n\n" + prompt
    task = dict(
        main=True,
        auxiliary=True,
        task_mode="review",
        title="Desktop",
        prompt=prompt,
        workdir=turn["cwd"],
        native_session_id=turn["session_id"],
        require_session=bool(turn["session_id"]),
        target_provider="codex" if engine == "codex-copilot" else engine,
        target_model=model,
        target_effort="" if body.effort == "none" else body.effort or "",
    )
    cancel = asyncio.Event()
    queue = asyncio.Queue()

    async def session(value):
        turn["session_id"] = value

    async def ignore(_):
        pass

    async def execute():
        try:
            return await host.ctx.runtime.run_turn(
                task,
                [*history, dict(role="user", content=body.text)],
                ignore,
                cancel,
                on_session=session,
                on_delta=queue.put,
                on_step=ignore,
                control=None,
            )
        finally:
            queue.put_nowait(None)

    worker = asyncio.create_task(execute())
    status, answer, pending = "failed", "", ""
    try:
        yield frame(turn_id=turn["turn_id"])
        while (chunk := await queue.get()) is not None:
            # Keep unfinished lines private across split credentials.
            pending += chunk
            if "\n" in pending and "-----BEGIN " not in pending:
                lines, pending = pending.rsplit("\n", 1)
                delta = redact_secrets(lines + "\n")
                answer += delta
                yield frame(delta=delta)
        result = await worker
        if not result.error and result.text:
            final = redact_secrets(result.text)
            if final.startswith(answer) and final != answer:
                yield frame(delta=final[len(answer) :])
            answer, status = final, "completed"
            if session_id := result.meta.get("native_session_id") or result.meta.get(
                "thread_id"
            ):
                turn["session_id"] = session_id
    except Exception:
        status = "failed"
    finally:
        if not worker.done():
            cancel.set()
            worker.cancel()
        # Starlette cancels the streaming scope on disconnect. Release the
        # durable reservation even when a user interrupts a running turn.
        with CancelScope(shield=True):
            await asyncio.gather(worker, return_exceptions=True)
            await asyncio.to_thread(finish, turn, status, answer)
    yield frame(status=status, answer=answer)
