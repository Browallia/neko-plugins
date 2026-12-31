import asyncio
import importlib
import json

import pytest
from conftest import DEV_PROJECTS, enable, new_host, wait_for_approval
from fastapi import HTTPException

from backend.core import storage


@pytest.mark.anyio
async def test_progress_uses_attention_without_model_and_replays_once(root, monkeypatch):
    host = await new_host(root)
    try:
        plugin = await enable(host, DEV_PROJECTS)
        module = importlib.import_module(plugin.__module__)
        runtime, store, models = module.runtime, module.store, module.models
        monkeypatch.setattr(runtime, "start", lambda pid: None)
        pid = (await runtime.create(models.Create(goal="MixCode"), "neko"))["id"]
        await runtime.update(pid, models.Update(summary="普通进展", expected_revision=1))
        with storage.database() as db:
            assert db.execute("SELECT count(*) FROM attention_items").fetchone()[0] == 0
        await runtime.close()
        store.update(pid, models.Update(expected_revision=2, summary="已换包", announce="milestone"))
        await runtime.load()
        async with asyncio.timeout(3):
            while True:
                with store.database() as db:
                    if not db.execute("SELECT 1 FROM project_announcements").fetchone():
                        break
                await asyncio.sleep(.02)
        with storage.database() as db:
            item = db.execute("SELECT * FROM attention_items WHERE item_key=?", ("progress:" + pid,)).fetchone()
            assert item["level"] == "followup" and "已换包" in item["summary"]
            assert item["revision"] == 3
        plugin.ctx.attention.flush()
        with storage.database() as db:
            assert not db.execute("SELECT 1 FROM continuation_plans").fetchone()
            assert not db.execute("SELECT 1 FROM messages WHERE NOT system_record").fetchone()
        with pytest.raises(HTTPException):
            store.update(pid, models.Update(expected_revision=3, blocker="决定", summary="冲突", announce="milestone"))
        events = []
        monkeypatch.setattr(module.forge, "settle", lambda receipt, status: events.append((receipt, status)))
        await runtime.update(pid, models.Update(expected_revision=3, action="archive"))
        receipt = dict(target_id="project:" + pid, event_keys=[])
        async with asyncio.timeout(3):
            while not events:
                await asyncio.sleep(.01)
        assert events[-1] == (dict(receipt, reset_revision=4), "archived")
        await runtime.update(pid, models.Update(expected_revision=4, action="unarchive"))
        async with asyncio.timeout(3):
            while events[-1][1] != "unarchived":
                await asyncio.sleep(.01)
        assert events[-1] == (dict(receipt, reset_revision=5), "unarchived")
        module.forge.confirm_reset(pid, 5)
        await runtime.update(pid, models.Update(expected_revision=5, blocker="需要决定"))
        module.forge.set_watches(pid, [{"last_state": "opened"}])
        assert module.api.room(pid)["watch_status"]
        await runtime.update(pid, models.Update(expected_revision=6, action="archive"))
        module.forge.set_watches(pid, [{"last_state": "opened"}])
        assert not module.api.room(pid)["monitoring"]["items"]
        restored = await runtime.update(pid, models.Update(expected_revision=7, action="unarchive"))
        assert restored["status"] == "waiting"
        with storage.database() as db:
            item = db.execute("SELECT * FROM attention_items WHERE item_key=?", ("project:" + pid,)).fetchone()
            assert item["status"] != "resolved" and item["revision"] == 8 and item["summary"] == "需要决定"
        with storage.database() as db:
            assert db.execute("SELECT status FROM attention_items WHERE item_key=?", ("progress:" + pid,)).fetchone()[0] == "resolved"
    finally:
        await host.close()


@pytest.mark.anyio
async def test_paused_project_accepts_before_execution_and_deduplicates_regrouped_events(root, monkeypatch):
    host = await new_host(root)
    try:
        plugin = await enable(host, DEV_PROJECTS)
        module = importlib.import_module(plugin.__module__)
        runtime, store, models = module.runtime, module.store, module.models
        monkeypatch.setattr(runtime, "start", lambda pid: None)
        pid = (await runtime.create(models.Create(goal="MixCode"), "neko"))["id"]
        await runtime.update(pid, models.Update(expected_revision=1, action="pause"))
        receipts = []
        monkeypatch.setattr(module.forge, "settle", lambda r, s: receipts.append((r["event_keys"], s)))

        async def send(keys):
            await plugin.on_forge_batch("forge_collab.batch_ready", dict(
                target_id="project:" + pid, event_keys=keys, message=" + ".join(keys),
                changes=[{"ref": "backend!485", "text": key} for key in keys],
            ))

        await send(["old", "also"])
        await send(["old", "also"])
        await send(["also", "fresh"])
        assert [s for _, s in receipts] == ["accepted"] * 3
        assert store.claim(pid) is None
        rows = store.messages(pid)
        assert len(rows) == 3 and "fresh" in rows[-1]["text"] and "also" not in rows[-1]["text"]
        store.update(pid, models.Update(expected_revision=2, action="resume"))
        _, first, _ = store.claim(pid)
        store.finish(first, "done", "ok")
        assert store.claim(pid)[1]["source"] == "forge"
        store.recover()
        await send(["old"])
        assert len(store.messages(pid)) == 4
    finally:
        await host.close()


@pytest.mark.anyio
async def test_unwatch_during_pause_revokes_only_matching_changes(root, monkeypatch):
    host = await new_host(root)
    try:
        plugin = await enable(host, DEV_PROJECTS)
        module = importlib.import_module(plugin.__module__)
        monkeypatch.setattr(module.runtime, "start", lambda pid: None)
        pid = (await module.runtime.create(module.models.Create(goal="MixCode")))["id"]
        await module.runtime.update(pid, module.models.Update(expected_revision=1, action="pause"))
        batch = dict(target_id="project:" + pid, event_keys=["a", "b"], message="first, second",
                     changes=[dict(ref="backend!485", text="first"), dict(ref="web!141", text="second")])
        await plugin.on_forge_batch("forge_collab.batch_ready", batch)
        await plugin.on_forge_watches_updated("forge_collab.watches_updated", dict(
            project_id=pid, watches=[], removed=["backend!485"],
        ))
        await plugin.on_forge_batch("forge_collab.batch_ready", batch)
        rows = module.store.messages(pid)
        assert len(rows) == 2
        assert "second" in rows[-1]["text"] and "first" not in rows[-1]["text"]
        await plugin.on_forge_watches_updated("forge_collab.watches_updated", dict(
            project_id=pid, watches=[], removed=["web!141"],
        ))
        assert module.store.messages(pid)[-1]["status"] == "archived"
    finally:
        await host.close()


@pytest.mark.anyio
async def test_native_main_only_can_authorize_project_follow(root, monkeypatch):
    import httpx
    from fastapi import FastAPI

    from backend.api import plugins
    from backend.api.chat import ChatExecution
    from backend.plugins import manager
    from backend.runtime import continuations
    from backend.safety.broker import get_approval_broker

    host = await new_host(root)
    monkeypatch.setattr(manager, "host", lambda: host)
    monkeypatch.setattr(plugins, "get_host", lambda: host)
    try:
        plugin = await enable(host, DEV_PROJECTS)
        module = importlib.import_module(plugin.__module__)
        pid = module.store.create(module.models.Create(goal="MixCode"), "user")["id"]
        with storage.database() as db:
            mid = db.execute("""INSERT INTO messages(domain,content,reply,created_at,archived)
                   VALUES('work','验收','',CURRENT_TIMESTAMP,0)""").lastrowid
        app = FastAPI()
        app.include_router(plugins.router)
        req = dict(operation="invoke", name=f"plugin__{DEV_PROJECTS}__follow_project",
                   message_id=mid, arguments=dict(action="add", project_id=pid, continue_with="独立验收"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     headers={"x-pa-safety-secret": get_approval_broker().hook_secret},
                                     base_url="http://127.0.0.1") as client:
            assert (await client.post(plugins.INTERNAL_PLUGIN_PATH, json=req)).status_code == 403
            assert not continuations.listing()
            app.state.chat_execution = ChatExecution(mid, mid, None, emit=lambda event: None)
            async with asyncio.TaskGroup() as group:
                request = group.create_task(client.post(plugins.INTERNAL_PLUGIN_PATH, json=req))
                approval = await wait_for_approval(req["name"], "main")
                assert approval["risk_level"] == "L1" and not continuations.listing()
                await asyncio.to_thread(get_approval_broker().resolve, approval["id"], "once")
                result = await asyncio.wait_for(request, timeout=5)
            assert result.status_code == 200 and result.json()["ok"], result.text
            assert continuations.listing()[0]["next_instruction"] == "独立验收"
            await plugin.invoke_tool("follow_project", dict(action="remove", project_id=pid))
            assert continuations.listing()[0]["status"] == "cancelled"
    finally:
        await host.close()


@pytest.mark.anyio
async def test_room_history_and_progress_do_not_revise_project(root, monkeypatch):
    host = await new_host(root)
    try:
        plugin = await enable(host, DEV_PROJECTS)
        module = importlib.import_module(plugin.__module__)
        store = module.store
        pid = store.create(module.models.Create(goal="MixCode"), "user")["id"]
        for index in range(43):
            store.enqueue(pid, str(index), "user", "补充要求")
        page = module.api.messages(pid)
        assert page["has_more"] and len(page["items"]) == 40
        older = module.api.messages(pid, before=page["items"][0]["id"])
        assert not older["has_more"] and len(older["items"]) == 4
        assert not module.api.messages(pid, after=page["items"][-1]["id"])["items"]
        assert module.api.room(pid)["queued"] == 44
        await plugin.on_forge_watches_updated("", dict(
            project_id=pid, watches=[dict(title="CI", last_ci_status="running")], total=80, automatic=False,
        ))
        room = module.api.room(pid)
        assert room["revision"] == 1 and room["monitoring"]["total"] == 80
        assert "monitoring" not in module.api.detail(pid)
    finally:
        await host.close()


@pytest.mark.anyio
async def test_announcement_is_transient_and_does_not_replace_the_current_summary(root, monkeypatch):
    host = await new_host(root)
    try:
        plugin = await enable(host, DEV_PROJECTS)
        module = importlib.import_module(plugin.__module__)
        runtime, store, models = module.runtime, module.store, module.models
        monkeypatch.setattr(runtime, "start", lambda pid: None)
        pid = (await runtime.create(models.Create(goal="产品上线"), "neko"))["id"]
        await runtime.close()
        with pytest.raises(ValueError, match="请指定提醒类型"):
            models.Update(expected_revision=1, announcement_text="访谈完成")
        store.update(pid, models.Update(expected_revision=1, summary="正在核对上线清单", announce="milestone",
                                       announcement_text="访谈完成\n[纪要](https://example.org/report)"))
        assert store.read(pid)["summary"] == "正在核对上线清单"
        assert "announcement_text" not in store.read(pid)
        store.update(pid, models.Update(expected_revision=2, title="新的项目名"))
        runtime.flush_announcements()
        with storage.database() as db:
            item = db.execute("SELECT * FROM attention_items WHERE item_key=?", ("progress:" + pid,)).fetchone()
            assert item["title"] == "访谈完成" and item["summary"] == "[纪要](https://example.org/report)"
            assert json.loads(item["payload_json"])["facts"] == dict(source_label="产品上线", status_label="暂无需你处理")
        with store.database(True) as db:
            db.execute("INSERT INTO project_announcements VALUES(?,?,?,?)", (pid, 4, "ready_for_review", "旧提醒"))
        runtime.flush_announcements()
        with storage.database() as db:
            item = db.execute("SELECT * FROM attention_items WHERE item_key=?", ("progress:" + pid,)).fetchone()
            assert item["summary"] == "旧提醒" and item["title"] == "可以验收"
    finally:
        await host.close()
