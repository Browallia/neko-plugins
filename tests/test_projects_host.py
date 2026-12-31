"""Integration with the real project-capable PA_HOST, with no model or external service."""

import asyncio
from uuid import uuid4

import httpx
import pytest
from conftest import DEV_PROJECTS, enable, new_host, wait_for_approval
from fastapi import FastAPI

from backend.api.plugins import router
from backend.core import config, storage
from backend.plugins import manager

BASE = f"/api/plugins/{DEV_PROJECTS}/api/projects"


def check_card(result, pid):
    assert result["ok"]
    view = result["_ui_view"]
    assert view["view_id"] == "project_progress"
    assert view["params"] == {"project_id": pid}
    assert view["deep_link"] == f"#projects/{pid}"
    assert view["spec"]["blocks"]
    return view


def test_workbench_and_tools_share_the_real_host(root, monkeypatch):
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("CODEX_HOME", str(root / "codex"))
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "tiny")
    monkeypatch.setenv("OLLAMA_STRONG_MODEL", "owner-only")
    monkeypatch.setattr(config, "CODEX_BIN", "")

    async def run():
        host = await new_host(root)
        previous = manager.host()
        manager.set_host(host)
        try:
            plugin = await enable(host, DEV_PROJECTS)
            assert plugin.ctx.runtime.caller_owner() is None
            app = FastAPI()
            app.include_router(router)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost"
            ) as client:
                body = dict(goal="检查发布文档", request_id=str(uuid4()))
                result = await client.post(BASE, json=body)
                assert result.status_code == 201, result.text
                project = result.json()
                pid = project["id"]
                path = BASE + "/" + pid
                assert project["tasks"] == plugin.ctx.runtime.list_tasks(pid) == []
                assert (await client.post(BASE, json=body)).json()["id"] == pid
                assert (
                    await client.post(BASE, json=dict(body, owner="main"))
                ).status_code == 422
                second = await plugin.invoke_tool(
                    "create_project", {"goal": "独立项目"}
                )
                assert second["ok"] and second["id"] != pid
                assert "tasks" not in second
                check_card(second, second["id"])
                assert len((await client.get(BASE)).json()["items"]) == 2
                listing = await plugin.invoke_tool("list_projects", {})
                assert len(listing["items"]) == 2 and "_ui_view" not in listing
                assert all(
                    "tasks" not in p and "document" not in p for p in listing["items"]
                )
                args = {"project_id": pid}
                snapshot = await plugin.invoke_tool("inspect_project", args)
                assert snapshot["revision"] == 1 and snapshot["goal"] == body["goal"]
                initial = check_card(snapshot, pid)
                assert (await client.get(path)).json()["tasks"] == []
                changed = await plugin.invoke_tool(
                    "update_project",
                    dict(
                        args,
                        expected_revision=1,
                        document="检查清单",
                        summary="完成初查",
                        next_step="复核",
                        criteria=[
                            dict(
                                text="验收",
                                evidence="评审通过，关闭 #141",
                                verified=True,
                            )
                        ],
                    ),
                )
                assert changed["ok"] and changed["revision"] == 2
                assert "_ui_view" not in changed
                assert "tasks" not in changed
                assert (await client.get(path)).json()["criteria"][0]["verified"]
                refreshed = await host.render_view(
                    DEV_PROJECTS,
                    initial["view_id"],
                    initial["params"],
                    viewport="mobile",
                )
                assert refreshed["deep_link"] == initial["deep_link"]
                assert "完成初查" in str(refreshed) and "复核" in str(refreshed)
                assert "检查清单" not in str(refreshed)
                assert (await client.get(path)).json()["document"] == "检查清单"
                assert (
                    await client.patch(
                        path, json=dict(expected_revision=1, document="旧文档")
                    )
                ).status_code == 409
                for fields in [
                    {"tracks": [{"title": "进展", "task_ids": [999]}]},
                    {
                        "criteria": [
                            {
                                "text": "检查",
                                "verified": True,
                                "evidence": "任务 #999 测试通过",
                            }
                        ]
                    },
                ]:
                    response = await client.patch(
                        path, json=dict(expected_revision=2, **fields)
                    )
                    assert response.status_code == 422
                sent = dict(text="请核对", request_id=str(uuid4()))
                first = await client.post(path + "/messages", json=sent)
                replay = await client.post(path + "/messages", json=sent)
                assert first.json()["message"]["id"] == replay.json()["message"]["id"]
                assert replay.json()["deduplicated"]
                relay = dict(args, text="补充要求", request_id=str(uuid4()))
                sent_card = check_card(
                    await plugin.invoke_tool("send_project_message", relay), pid
                )
                assert relay["text"] not in str(sent_card)
                async with asyncio.timeout(10):
                    while (await client.get(path)).json()["status"] == "running":
                        await asyncio.sleep(0.02)
                # No configured CLI: a real failure, never a synthetic success.
                assert (await client.get(path)).json()["status"] == "failed"
                messages = (await client.get(path + "/messages")).json()["items"]
                assert [
                    (m["role"], m["text"]) for m in messages if m["role"] != "assistant"
                ] == [
                    ("user", body["goal"]),
                    ("user", sent["text"]),
                    ("system", relay["text"]),
                ]
                assert messages[-1]["status"] == "failed"
                assert all(m["status"] in {"failed", "stopped"} for m in messages)
                paused = await plugin.invoke_tool(
                    "control_project", dict(args, expected_revision=2, action="pause")
                )
                assert paused["status"] == "paused"
                assert "tasks" not in paused
                assert "已暂停" in str(check_card(paused, pid))
                refused = await plugin.invoke_tool(
                    "send_project_message", dict(relay, request_id=str(uuid4()))
                )
                assert not refused["ok"] and "_ui_view" not in refused
                assert (
                    await client.post(
                        path + "/messages",
                        json=dict(text="停止接收", request_id=str(uuid4())),
                    )
                ).status_code == 409
                # Cancel a queued host task before it starts. Only the host's actual
                # outbox pump may post its receipt; no fabricated model result.
                from backend.runtime import owned_tasks

                desktop = (await client.get(BASE + "/desktop-models")).json()
                assert any(m["id"] == "neko/ollama/tiny" for m in desktop["models"])
                previous_default = plugin.ctx.runtime.resolve_route("review")
                pair = {"provider": "ollama", "model": "owner-only"}
                selected = await client.patch(path + "/owner-route", json=dict(expected_revision=0, route=pair))
                assert selected.status_code == 200 and selected.json()["resolved"] == pair
                assert (await client.get(BASE + "/desktop-models")).json() == desktop
                assert plugin.ctx.runtime.resolve_route("review") == previous_default

                owner = f"{DEV_PROJECTS}/{pid}"
                task = owned_tasks.dispatch(
                    owner,
                    str(uuid4()),
                    {
                        "prompt": "检查文档",
                        "target_provider": "ollama",
                        "target_model": "tiny",
                        "task_mode": "review",
                    },
                )
                tid = task["id"]
                with storage.database() as db:
                    row = db.execute("SELECT target_model FROM subtasks WHERE id=?", (tid,)).fetchone()
                    assert row[0] == "tiny"
                assert task["message_id"] is None
                owned_tasks.invoke(
                    owner, str(uuid4()), "cancel_subtask", {"subtask_id": tid}
                )
                async with asyncio.timeout(10):
                    while True:
                        rows = (await client.get(path + "/messages")).json()["items"]
                        if len(rows) > len(messages):
                            break
                        await asyncio.sleep(0.05)
                assert rows[-1]["role"] == "system" and rows[-1]["status"] == "queued"
                assert f"#{tid}" in rows[-1]["text"]
                assert (await client.get(path)).json()["tasks"][0]["id"] == tid
                listing = (await client.get(BASE)).json()["items"]
                entry = next(p for p in listing if p["id"] == pid)
                assert entry["tasks"][0]["id"] == tid
                assert set(entry["tasks"][0]) <= {"id", "status", "delivery_status"}
                inspected = await plugin.invoke_tool("inspect_project", args)
                assert inspected["task_count"] == 1
                assert set(inspected["tasks"][0]) <= {
                    "id",
                    "title",
                    "status",
                    "delivery_status",
                    "attempt",
                }
                assert inspected["criteria"][0]["verified"]
                assert (await client.get(BASE + "/" + second["id"])).json()[
                    "tasks"
                ] == []
                rejected = await client.patch(
                    path,
                    json=dict(
                        expected_revision=3,
                        criteria=[
                            dict(
                                text="检查",
                                verified=True,
                                evidence=f"任务 #{tid} 声称已完成",
                            )
                        ],
                    ),
                )
                assert rejected.status_code == 422
                archived = await client.patch(
                    path, json=dict(expected_revision=3, action="archive")
                )
                assert archived.json()["status"] == "archived"
                refreshed = await host.render_view(
                    DEV_PROJECTS, initial["view_id"], initial["params"]
                )
                assert refreshed["deep_link"] == initial[
                    "deep_link"
                ] and "已归档" in str(refreshed)
                async with asyncio.timeout(10):
                    while True:
                        with storage.database() as db:
                            receipt = db.execute(
                                "SELECT delivery_id,status FROM owned_outbox WHERE owner=?",
                                (owner,),
                            ).fetchone()
                        if receipt["status"] == "archived":
                            break
                        await asyncio.sleep(0.05)
                history = (await client.get(path + "/messages")).json()["items"]
                assert history == [*messages, dict(rows[-1], status="archived")]
                with storage.database() as db:
                    assert (
                        db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
                    )
        finally:
            await host.close()
            manager.set_host(previous)

    asyncio.run(run())


@pytest.mark.parametrize("grouped", [False, True])
def test_project_input_dispatch_and_receipt_without_linked_directory(root, monkeypatch, grouped):
    """Real HTTP, main tools, owner queue, worktree and receipt. Stub only inference."""
    import subprocess
    from pathlib import Path

    from backend.agent.tools import execute_tool
    from backend.runtime import runners, subtask_review, subtasks
    from backend.safety.broker import get_approval_broker
    from backend.safety.policy import SafetyContext, safety_context
    from neko_plugin_sdk import RunnerResult

    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    monkeypatch.setattr(subtasks, "_classify_terminal", lambda *a, **kw: None)
    monkeypatch.setattr(subtask_review, "submit", lambda *a, **kw: None)
    source = root.resolve() / "other"
    source.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=source, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "-c", "commit.gpgSign=false", "commit", "-qm", "base", "--allow-empty"],
                   cwd=source, check=True)
    results = asyncio.Queue()
    worker = []
    group = []
    instruction = "修复并测试，先不要推送"

    async def model(task, messages, *args, **kwargs):
        if "_lead" not in task:
            worker.append((Path(task["workdir"]), task["prompt"], messages))
            return RunnerResult("完成")
        lead = task["_lead"]
        check = await lead.invoke("inspect_project", {"workdir": str(source)}, "check")
        if lead.instruction == instruction and not worker:
            dispatched = await lead.invoke("dispatch_subtask", {
                "target_provider": "ollama", "workdir": str(source), "task_kind": "code",
                "task_mode": "execute", "base_ref": "main", "prompt": "检查并修复",
            }, "write")
            if grouped:
                second = await lead.invoke("dispatch_subtask", {
                    "target_provider": "ollama", "workdir": str(source), "task_mode": "review",
                    "prompt": "独立检查",
                }, "check2")
                group.extend([dispatched["data"]["subtask_id"], second["data"]["subtask_id"]])
                plan = await lead.invoke("schedule_continuation", {
                    "wait_for_subtask_ids": group, "instruction": "综合两项结果",
                }, "together")
                assert plan["ok"], plan
        elif not lead.instruction:
            dispatched = await lead.invoke("dispatch_subtask", {"prompt": "伪造用户指令"}, "fake")
            if grouped and "后续要求：综合两项结果" in task["prompt"].split("用户在项目中发来的消息：")[-1] and group:
                assert "综合两项结果" in task["prompt"]
                assert all(f"#{tid}（第 1 次" in task["prompt"] for tid in group)
                assert "delivery_status" in task["prompt"]
                group.clear()
        else:
            dispatched = None
        results.put_nowait((lead.instruction, check, dispatched))
        return RunnerResult("完成")

    monkeypatch.setattr(runners, "run_subtask", model)

    async def run():
        host = await new_host(root)
        host.runtime_executor = model
        previous = manager.host()
        manager.set_host(host)
        try:
            plugin = await enable(host, DEV_PROJECTS)
            app = FastAPI()
            app.include_router(router)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://localhost") as client:
                response = await client.post(BASE, json={"goal": "跟进评审", "request_id": str(uuid4())})
                assert response.status_code == 201, response.text
                pid = response.json()["id"]
                assert (await results.get())[0] == "跟进评审"
                path = BASE + "/" + pid
                assert (await client.get(path, params={"workdir": str(source)})).status_code == 403
                message = {"text": instruction, "request_id": str(uuid4())}
                response = await client.post(path + "/messages", json=message)
                assert response.status_code == 200
                original, checked, dispatched = await results.get()
                assert original == instruction and checked["ok"] and dispatched["ok"], (original, checked, dispatched)
                assert (await client.post(path + "/messages", json=message)).json()["deduplicated"]
                row = subtasks.claim()
                assert row["id"] == dispatched["data"]["subtask_id"]
                await subtasks.execute(row)
                checkout, prompt, messages = worker[0]
                assert checkout != source and (checkout / ".git").is_file()
                assert instruction in prompt and instruction in str(messages)
                if grouped:
                    second = subtasks.claim()
                    assert second["id"] == group[1]
                    await subtasks.execute(second)
                original, _, denied = await results.get()
                assert original is None and not denied["ok"]
                assert (await client.get(path)).json()["workdirs"] == []

            name = "plugin__" + DEV_PROJECTS + "__send_project_message"
            relay = dict(project_id=pid, request_id=str(uuid4()), text="只核对改动")
            with storage.database() as db:
                mid = db.execute(
                    "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,'',CURRENT_TIMESTAMP,0)",
                    (relay["text"],),
                ).lastrowid
            async with asyncio.TaskGroup() as approvals:
                with safety_context(SafetyContext(message_id=mid, user_message_id=mid)):
                    relay_call = approvals.create_task(asyncio.to_thread(execute_tool, name, relay, {"id": mid}))
                approval = await wait_for_approval(name, "main")
                assert approval["risk_level"] == "L1"
                await asyncio.to_thread(get_approval_broker().resolve, approval["id"], "once")
                ok, response, _, _ = await asyncio.wait_for(relay_call, timeout=5)
                assert ok, response
            assert (await results.get())[0] == relay["text"]
            await plugin.invoke_tool("send_project_message", dict(relay, request_id=str(uuid4())))
            original, checked, dispatched = await results.get()
            assert not original and not checked["ok"] and not dispatched["ok"]
        finally:
            manager.set_host(previous)
            await host.close()

    asyncio.run(asyncio.wait_for(run(), 15))
