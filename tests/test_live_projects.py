"""Run the installed workbench through the host's HTTP and authorization paths."""
import asyncio
import importlib
from uuid import uuid4

import httpx
import pytest
from conftest import DEV_PROJECTS, enable, new_host
from fastapi import FastAPI

from backend.api.plugins import router
from backend.core import config
from backend.plugins import manager
from neko_plugin_sdk import RunnerResult


@pytest.mark.parametrize("kind", ["local", "registry"])
def test_live_project(root, monkeypatch, kind):
    from neko_plugin_sdk import RuntimeExecutionPort

    if kind == "registry":
        # Even if a host advertises a newer protocol, the local queue never
        # opens a second host-managed inbox, including on plugin reload.
        monkeypatch.setattr(RuntimeExecutionPort, "supports_live_input", True, raising=False)
        monkeypatch.setattr(RuntimeExecutionPort, "live_input_version", 99, raising=False)
        monkeypatch.setattr(RuntimeExecutionPort, "live_session",
                            lambda *_: pytest.fail("unexpected host inbox"), raising=False)
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    calls = asyncio.Queue()
    from backend.plugins.sdk import PluginContext

    emit = PluginContext.emit_domain_event
    watches = []

    def observe(ctx, event, payload):
        if event == "dev_projects.watch_requested":
            watches.append(payload)
            return True
        return emit(ctx, event, payload)

    monkeypatch.setattr(PluginContext, "emit_domain_event", observe)

    async def model(task, messages, progress, cancel, **kwargs):
        lead = task["_lead"]
        await calls.put((lead.instruction, list(lead.schemas), cancel, messages))
        if not getattr(lead, "direct_input", bool(lead.instruction)):
            return RunnerResult("https://example.invalid/demo/repo/issues/17")
        if lead.instruction == "检查额度":
            return RunnerResult(None, error="当前模型的额度已用完。", meta={"failure_kind": "quota_exhausted"})
        if lead.instruction == "检查实现":
            await kwargs["on_step"]({"kind": "task", "title": "已向任务 #243 发送更正", "task_id": 243, "attempt": 1})
            await progress("MCP · neko_app.get_subtask_result private")
            await kwargs["on_step"]({"kind": "thinking", "title": "private"})
        if lead.instruction == "异常测试":
            raise RuntimeError("offline")
        if lead.instruction in ("检查实现", "暂时等待"):
            await cancel.wait()
            return RunnerResult("过期回答")
        return RunnerResult("已按更正核对")


    async def run():
        previous = manager.host()
        host = await new_host(root)
        host.runtime_executor = model
        manager.set_host(host)
        try:
            plugin = await enable(host, DEV_PROJECTS, kind)
            module = importlib.import_module(plugin.__class__.__module__)
            app = FastAPI()
            app.include_router(router)
            base = f"/api/plugins/{DEV_PROJECTS}/api/projects"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                async def send(url, **body):
                    res = await client.post(url, json={"request_id": str(uuid4()), **body})
                    assert res.status_code in (200, 201, 202), res.text
                    return res.json()

                pid = (await send(base, goal="检查实现"))["id"]
                path = f"{base}/{pid}/messages"
                first, tools, cancel, _ = await asyncio.wait_for(calls.get(), 4)
                assert first == "检查实现" and "dispatch_subtask" in tools
                active = (await client.get(f"{base}/{pid}")).json()["active"]
                assert active["title"] == "已向任务 #243 发送更正"
                assert active["detail"] == "任务 #243 · 第 1 次执行"
                uid = str(uuid4())
                await send(path, text="只分析，不修改", request_id=uid)
                await asyncio.wait_for(cancel.wait(), 3)
                second, tools, _, _ = await asyncio.wait_for(calls.get(), 4)
                assert second == "只分析，不修改"
                assert "dispatch_subtask" in tools
                assert (await send(path, text="只分析，不修改", request_id=uid))["deduplicated"]
                async with asyncio.timeout(4):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                assert [m["text"] for m in module.store.messages(pid)] == ["检查实现", "只分析，不修改", "已按更正核对"]
                await send(path, text="暂时等待")
                _, _, cancel, _ = await asyncio.wait_for(calls.get(), 4)
                active = module.runtime.activity(pid)
                stop = await client.post(path + "/" + str(active["message_id"]) + "/stop", json={})
                assert stop.status_code == 200, stop.text
                await asyncio.wait_for(cancel.wait(), 2)
                await send(path, text="核实范围")
                last, _, _, _ = await asyncio.wait_for(calls.get(), 4)
                assert last == "核实范围"
                async with asyncio.timeout(4):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                await send(path, text="异常测试")
                assert (await asyncio.wait_for(calls.get(), 4))[0] == "异常测试"
                async with asyncio.timeout(4):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                assert module.store.messages(pid)[-1]["status"] == "failed"
                # A worker can claim another message after clearing its activity.
                # Let it exit before manually claiming the simulated crash.
                async with asyncio.timeout(4):
                    while pid in module.runtime._workers:
                        await asyncio.sleep(.01)
                # Reproduce a process exit between execution start and reply.
                with monkeypatch.context() as patch:
                    patch.setattr(module.runtime, "start", lambda _: None)
                    await send(path, text="恢复待处理消息")
                _, msg, _ = module.store.claim(pid)
                assert msg["epoch"] > 0
                await host.reload(DEV_PROJECTS)
                plugin = host.get(DEV_PROJECTS).instance
                module = importlib.import_module(plugin.__class__.__module__)
                assert module.store.messages(pid)[-1]["status"] == "failed"
                assert calls.empty()  # an interrupted run must never be dispatched again
                git = await enable(host, "neko-plugin-forge-collab", kind)
                event = dict(project_id=pid, target_id="project:" + pid, event_keys=["event-one"],
                             delivery_id="batch-1", count=1, attempt=1, message="评审进展", followup_id=None)
                assert git.ctx.emit_domain_event("forge_collab.batch_ready", event)
                instruction, schemas, _, history = await asyncio.wait_for(calls.get(), 4)
                assert instruction is None
                assert not {"read_file", "write_file", "dispatch_subtask"}.intersection(schemas)
                assert "只分析，不修改" in str(history)
                async with asyncio.timeout(4):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                assert not watches
                await send(path, text="继续核实")
                assert (await asyncio.wait_for(calls.get(), 4))[0] == "继续核实"
                async with asyncio.timeout(4):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                await send(path, text="检查额度")
                assert (await asyncio.wait_for(calls.get(), 4))[0] == "检查额度"
                async with asyncio.timeout(4):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                page = await client.get(path)
                assert page.status_code == 200, page.text
                failure = page.json()["items"][-1]
                assert failure["owner_route"]["failure_kind"] == "quota_exhausted"
                assert failure["retry_text"] == "检查额度"
                assert "request_id" not in failure
        finally:
            await host.close()
            manager.set_host(previous)

    asyncio.run(run())


def test_committed_result_suppresses_second_owner_answer(root, monkeypatch):
    from backend.runtime import owned_tasks, subtasks


    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    monkeypatch.setattr(owned_tasks, "_POLL", 0.05)
    supported = False
    calls = []

    async def model(task, messages, progress, cancel, **kwargs):
        lead = task["_lead"]
        nonlocal supported
        calls.append(getattr(lead, "direct_input", bool(lead.instruction)))
        supported = "include_in_reply" in lead.schemas["get_subtask_result"]["function"]["parameters"]["properties"]
        if not calls[-1]:
            return RunnerResult("补充回执")
        response = await lead.invoke("dispatch_subtask", {
            "target_provider": "ollama", "prompt": "只核对原要求", "task_mode": "review",
        }, "inspect")
        tid = response["data"]["subtask_id"]
        assert subtasks.claim()["id"] == tid
        subtasks.finish(tid, 1, "done", result="已核对")
        async with asyncio.timeout(5):
            while not any(m["role"] == "system" for m in module.store.messages(lead.subject)):
                await asyncio.sleep(.02)
        args = {"subtask_id": tid}
        if supported:
            args["include_in_reply"] = True
        out = await lead.invoke("get_subtask_result", args, "read")
        assert out["data"]["subtask"]["result"] == "已核对"
        return RunnerResult(f"核对完成 #{tid}")

    async def run():
        nonlocal module
        prior = manager.host()
        host = await new_host(root, runtime_executor=model)
        manager.set_host(host)
        try:
            plugin = await enable(host, DEV_PROJECTS, "registry")
            module = importlib.import_module(plugin.__class__.__module__)
            app = FastAPI()
            app.include_router(router)
            base = f"/api/plugins/{DEV_PROJECTS}/api/projects"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                result = await client.post(base, json={"request_id": str(uuid4()), "goal": "核对后给一个结论"})
                pid = result.json()["id"]
                async with asyncio.timeout(8):
                    while True:
                        rows = (await client.get(f"{base}/{pid}/messages")).json()["items"]
                        if any(m.get("task_receipt") and m["status"] == "done" for m in rows):
                            break
                        await asyncio.sleep(.03)
                assert calls == ([True] if supported else [True, False])
                replies = [m for m in rows if m["role"] == "assistant"]
                assert len(replies) == (1 if supported else 2) and "核对完成" in replies[0]["text"] and "#1" in replies[0]["text"]
        finally:
            await host.close()
            manager.set_host(prior)

    module = None
    asyncio.run(run())


def test_only_opted_in_user_posts_mount_the_host_tool_registry(root, monkeypatch):
    from neko_plugin_sdk import RuntimeExecutionPort

    if not hasattr(RuntimeExecutionPort, "codex_session_choices"):
        pytest.skip("旧版宿主未开放本机工具")
    from backend.runtime import mcp_tools

    async def offline(registry):
        return []

    monkeypatch.setattr(mcp_tools, "mount", offline)
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    calls = asyncio.Queue()

    prompts = []

    async def model(task, *args, **kwargs):
        prompts.append(task["prompt"])
        calls.put_nowait(("run_command" in task["_lead"].schemas, task["_lead"].instruction))
        return RunnerResult("已读取")

    async def run():
        prior = manager.host()
        host = await new_host(root, runtime_executor=model)
        manager.set_host(host)
        try:
            plugin = await enable(host, DEV_PROJECTS)
            module = importlib.import_module(plugin.__class__.__module__)
            app = FastAPI()
            app.include_router(router)
            prefix = f"/api/plugins/{DEV_PROJECTS}"
            base = f"{prefix}/api/projects"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                created = await client.post(base, json={"request_id": str(uuid4()), "goal": "建项目"})
                room = base + "/" + created.json()["id"]
                assert await asyncio.wait_for(calls.get(), 5) == (False, "建项目")
                from backend.api.versioned_static import (
                    WORKBENCH_COOKIE,
                    _workbench_cookie,
                )

                async def post(selected, text):
                    path = room + "/messages"
                    headers = {}
                    if selected:
                        path = path.replace("/api/plugins/", "/api/session-input/").replace("/api/projects", "/projects")
                        headers = {"origin": "http://localhost", "sec-fetch-site": "same-origin",
                                   "x-neko-interaction": "editor",
                                   "cookie": WORKBENCH_COOKIE + "=" + _workbench_cookie("localhost", "test")}
                    return await client.post(path, json={"text": text, "request_id": str(uuid4())}, headers=headers)

                for enabled, selected in ((False, True), (True, False), (True, True), (False, True)):
                    response = await client.patch(prefix + "/preferences", json={"owner_tools": {"enabled": enabled}})
                    assert response.status_code == 200, response.text
                    message = await post(selected, "只读样例")
                    assert message.status_code == 200, message.text
                    assert await asyncio.wait_for(calls.get(), 5) == (enabled and selected, "只读样例")
                pid = room.rsplit("/", 1)[-1]
                async with asyncio.timeout(5):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                # Hold the scheduler only. Both POST requests still go through
                # the actual inbox, identity check, and transactional storage.
                response = await client.patch(prefix + "/preferences", json={"owner_tools": {"enabled": True}})
                assert response.status_code == 200
                with monkeypatch.context() as patch:
                    patch.setattr(module.runtime, "start", lambda *_: None)
                    for selected, text in ((True, "检查 A"), (False, "先读说明")):
                        sent = await post(selected, text)
                        assert sent.status_code == 200
                module.runtime.start(pid)
                assert await asyncio.wait_for(calls.get(), 5) == (False, "检查 A\n先读说明")
                async with asyncio.timeout(5):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                assert calls.empty()
                marker = "event-text-42"
                await module.runtime.forge.batch(
                    dict(target_id="project:" + pid, message=marker, event_keys=["fixture.1"]), module.runtime.send,
                )
                assert await asyncio.wait_for(calls.get(), 5) == (False, None)
                assert marker in prompts[-1]
                async with asyncio.timeout(5):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                assert (await post(True, "只核对进度")).status_code == 200
                assert await asyncio.wait_for(calls.get(), 5) == (True, "只核对进度")
                assert marker not in prompts[-1]
        finally:
            await host.close()
            manager.set_host(prior)

    asyncio.run(run())


def test_picker_requires_interactive_scope_and_does_not_grant_model_access(root, monkeypatch):
    import sqlite3

    from test_projects import codex_fixture

    from neko_plugin_sdk import RuntimeExecutionPort

    if not hasattr(RuntimeExecutionPort, "codex_session_choices"):
        pytest.skip("旧版宿主没有会话选择器")
    from backend.api.versioned_static import WORKBENCH_COOKIE, _workbench_cookie

    sid, archived = codex_fixture(root, monkeypatch)
    with sqlite3.connect(root / "state_5.sqlite") as db:
        for col in ("title", "cwd", "updated_at"):
            db.execute(f"ALTER TABLE threads ADD COLUMN {col}")
        db.execute("UPDATE threads SET title='Sample',cwd='/tmp/sample',updated_at=10")
        db.execute("UPDATE threads SET archived=1 WHERE id=?", (archived,))
    seen = []

    async def model(task, messages, *args, **kwargs):
        seen.append(messages)
        return RunnerResult("收到")

    async def run():
        previous = manager.host()
        host = await new_host(root, runtime_executor=model)
        manager.set_host(host)
        try:
            dev = await enable(host, DEV_PROJECTS)
            with pytest.raises(PermissionError):
                dev.ctx.runtime.codex_session_choices()
            app = FastAPI()
            app.include_router(router)
            base = f"/api/session-input/{DEV_PROJECTS}/projects"
            headers = {"origin": "http://localhost", "sec-fetch-site": "same-origin",
                       "x-neko-interaction": "picker",
                       "cookie": WORKBENCH_COOKIE + "=" + _workbench_cookie("localhost", "test")}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as c:
                path = base + "/session-choices"
                data = dict(request_id=str(uuid4()), query="SAMPLE")
                assert (await c.post(path, json=data)).status_code == 403
                ordinary = f"/api/plugins/{DEV_PROJECTS}/api/projects/session-choices"
                assert (await c.post(ordinary, json=data, headers=headers)).status_code == 403
                choices = (await c.post(path, headers=headers, json=data)).json()
                assert [item["id"] for item in choices["items"]] == [sid]
                assert "question" not in str(choices)
                preview = dict(request_id=str(uuid4()), preview=sid)
                page = await c.post(path, headers=headers, json=preview)
                assert "question" in page.text and "hidden" not in page.text
                assert (await c.post(path, headers=headers, json=dict(preview, preview=archived))).status_code == 404
                assert not seen
                body = dict(request_id=str(uuid4()), goal="开始工作", session_id=sid)
                created = await c.post(base + "/from-session", headers=headers, json=body)
                assert created.status_code == 201
                assert created.json()["codex_sessions"] == [sid]
                assert "question" not in str(seen)
        finally:
            await host.close()
            manager.set_host(previous)

    asyncio.run(run())
