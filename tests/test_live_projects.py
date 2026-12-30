"""Run the installed workbench through the host's HTTP and authorization paths."""
import asyncio
import importlib
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from conftest import DEV_PROJECTS, enable, new_host
from fastapi import FastAPI

from backend.api.plugins import router
from backend.core import config, storage
from backend.plugins import manager
from backend.safety.policy import get_policy_engine
from neko_plugin_sdk import RunnerResult, RuntimeExecutionPort

pytestmark = pytest.mark.skipif(not hasattr(RuntimeExecutionPort, "live_session"), reason="host lacks live input")


@pytest.mark.parametrize("kind", ["local", "registry"])
def test_live_project(root, monkeypatch, kind):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    calls = asyncio.Queue()
    hold = asyncio.Event()

    async def model(task, messages, progress, cancel, **kwargs):
        lead = task["_lead"]
        await calls.put((lead.instruction, list(lead.schemas), cancel, messages))
        if lead.instruction == "检查额度":
            return RunnerResult(None, error="当前模型的额度已用完。", meta={"failure_kind": "quota_exhausted"})
        if lead.instruction == "检查实现":
            await kwargs["on_step"]({"kind": "task", "title": "已向任务 #243 发送更正", "task_id": 243, "attempt": 1})
            await progress("MCP · neko_app.get_subtask_result private")
            await kwargs["on_step"]({"kind": "thinking", "title": "private"})
        if lead.instruction == "异常测试":
            raise RuntimeError("offline")
        if lead.instruction in ("检查实现", "暂时等待"):
            await hold.wait()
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
                assert second == "检查实现\n只分析，不修改"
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
                live = module.runtime.live
                _, msg, _ = live.claim(pid)
                with storage.database() as db:
                    db.execute("UPDATE owned_executions SET state='running' WHERE execution_id=?",
                               (msg["_ticket"]["execution_id"],))
                await host.reload(DEV_PROJECTS)
                assert (await asyncio.wait_for(calls.get(), 4))[0] == "恢复待处理消息"
                plugin = host.get(DEV_PROJECTS).instance
                module = importlib.import_module(plugin.__class__.__module__)
                async with asyncio.timeout(4):
                    while module.runtime.activity(pid):
                        await asyncio.sleep(.01)
                assert module.store.messages(pid)[-1]["status"] == "done"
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
                failure = (await client.get(path)).json()["items"][-1]
                assert failure["owner_route"]["failure_kind"] == "quota_exhausted"
                assert failure["retry_text"] == "检查额度"
                assert "request_id" not in failure
        finally:
            hold.set()
            await host.close()
            manager.set_host(previous)

    asyncio.run(run())


def test_committed_result_suppresses_second_owner_answer(root, monkeypatch):
    from backend.runtime import owned_tasks, subtasks

    if not hasattr(owned_tasks, "committed_result"):
        pytest.skip("host predates explicit result references")
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    monkeypatch.setattr(owned_tasks, "_POLL", 0.05)
    calls = []

    async def model(task, messages, progress, cancel, **kwargs):
        lead = task["_lead"]
        calls.append(lead.direct_input)
        if not lead.direct_input:
            return RunnerResult("不应再次生成")
        response = await lead.invoke("dispatch_subtask", {
            "target_provider": "ollama", "prompt": "只核对原要求", "task_mode": "review",
        }, "inspect")
        tid = response["data"]["subtask_id"]
        assert subtasks.claim()["id"] == tid
        subtasks.finish(tid, 1, "done", result="已核对")
        async with asyncio.timeout(5):
            while not any(m["role"] == "system" for m in module.store.messages(lead.subject)):
                await asyncio.sleep(.02)
        out = await lead.invoke("get_subtask_result", {"subtask_id": tid, "include_in_reply": True}, "read")
        assert out["data"]["subtask"]["result"] == "已核对"
        return RunnerResult("核对完成")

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
                assert calls == [True]
                replies = [m for m in rows if m["role"] == "assistant"]
                assert len(replies) == 1 and "核对完成" in replies[0]["text"] and "#1" in replies[0]["text"]
        finally:
            await host.close()
            manager.set_host(prior)

    module = None
    asyncio.run(run())


def test_recover_lost_write_and_review_unproven_result(root, monkeypatch):
    asyncio.run(_recover_lost_write(root, monkeypatch))


async def _recover_lost_write(root, monkeypatch):
    from backend.runtime.live_operations import Operation

    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    calls = []
    previous = manager.host()

    async def model(task, messages, progress, cancel, **kwargs):
        lead = task["_lead"]
        calls.append(lead.instruction)
        if len(calls) == 1:
            result = await lead.invoke("update_project", {"expected_revision": 1, "summary": "完成核对"}, "update")
            assert result["ok"]
        return RunnerResult("已收到")

    record = Operation._record

    def lost(self, result):
        return record(self, None)

    monkeypatch.setattr(Operation, "_record", lost)
    host = await new_host(root, runtime_executor=model)
    manager.set_host(host)
    try:
        plugin = await enable(host, DEV_PROJECTS)
        module = importlib.import_module(plugin.__class__.__module__)
        app = FastAPI()
        app.include_router(router)
        base = f"/api/plugins/{DEV_PROJECTS}/api/projects"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            response = await client.post(base, json={"request_id": str(uuid4()), "goal": "检查文档"})
            pid = response.json()["id"]
            path = base + "/" + pid
            port = module.runtime.live.session(pid)

            async def idle():
                async with asyncio.timeout(5):
                    while (await client.get(path)).json()["status"] == "running":
                        await asyncio.sleep(.03)

            await idle()
            assert module.store.read(pid)["summary"] == "完成核对"
            assert not port.status()["restricted"]
            assert len(calls) == 2
            with storage.database() as db:
                item = db.execute("SELECT * FROM owned_operations WHERE action LIKE '%update_project'").fetchone()
                assert item["state"] == "done"
                db.execute("UPDATE owned_operations SET state='unknown',result=NULL WHERE operation_id=?",
                           (item["operation_id"],))

            # Rebuild both plugin and worker state. The document's transaction
            # is the only evidence left after losing the host-side result.
            await host.reload(DEV_PROJECTS)
            module = importlib.import_module(host.get(DEV_PROJECTS).instance.__class__.__module__)
            port = module.runtime.live.session(pid)
            async with asyncio.timeout(4):
                while port.status()["restricted"]:
                    await asyncio.sleep(.02)
            assert module.store.read(pid)["revision"] == 2
            with storage.database() as db:
                # Lose evidence of an unrelated external effect. Never guess its outcome.
                oid = str(uuid4())
                db.execute("""UPDATE owned_operations SET action=?,operation_id=?,state='unknown',result=NULL
                              WHERE operation_id=?""", ("plugin__x__follow_git", oid, item["operation_id"]))
            await client.post(path + "/messages", json={"request_id": str(uuid4()), "text": "继续核对"})
            async with asyncio.timeout(4):
                while not (room := (await client.get(path)).json()).get("waiting_for_check"):
                    await asyncio.sleep(.02)
            assert room["waiting_for_check"] and room["checks"][0]["operation_id"] == oid
            assert len(calls) == 2
            review = path + "/operations/review"
            body = {"execution_id": item["execution_id"], "operation_id": oid}
            assert (await client.post(review, json=dict(body, operation_id=str(uuid4())))).status_code == 409
            assert (await client.post(review, json=dict(body, ok=True))).status_code == 422
            assert port.status()["restricted"]
            assert (await client.post(review, json=body)).status_code == 200
            assert (await client.post(review, json=body)).status_code == 409
            await idle()
            assert len(calls) == 3 and not port.status()["restricted"]
            assert not (await client.get(path)).json()["waiting_for_check"]

            policy = get_policy_engine()
            decision = SimpleNamespace(level="L1", fingerprint="same", suggested_rule=None)
            key = f"lead:{DEV_PROJECTS}/{pid}"
            policy.allow_for_session(key, "fp:edit:same")
            assert policy.is_session_allowed(key, decision, "edit")
            rev = (await client.get(path)).json()["revision"]
            paused = await client.patch(path, json={"action": "pause", "expected_revision": rev})
            assert paused.status_code == 200
            assert not policy.is_session_allowed(key, decision, "edit")
            rev = (await client.get(path)).json()["revision"]
            resumed = await client.patch(path, json={"action": "resume", "expected_revision": rev})
            assert resumed.status_code == 200
            await client.post(path + "/messages", json={"request_id": str(uuid4()), "text": "恢复后检查"})
            await idle()
            assert calls[-1] == "恢复后检查"
    finally:
        await host.close()
        manager.set_host(previous)
