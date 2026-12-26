"""Host integration with only the model response replaced. No external CLI or service."""

import asyncio
import json
from uuid import uuid4

from conftest import DEV_PROJECTS, enable, new_host

from backend.agent import tools
from backend.core import config, storage
from backend.plugins import manager
from backend.runtime import owned_tasks, runners, subtasks
from neko_plugin_sdk import RunnerResult


def test_two_projects_recover_results_only_in_the_correct_conversation(root, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    monkeypatch.setattr(owned_tasks, "_POLL", 0.05)
    calls = {}
    outcomes = []

    async def model(task, messages, progress, cancel, **kwargs):
        lead = task["_lead"]
        history = calls.setdefault(lead.project, [])
        history.append(str(messages))
        if len(history) == 1:
            response = await lead.invoke("dispatch_subtask", {
                "target_provider": "ollama", "prompt": "检查项目资料", "task_mode": "review",
            }, "inspect")
        else:
            response = await lead.invoke("update_project", {
                "expected_revision": 1, "summary": "已经收到任务结果",
            }, "report")
        outcomes.append(response)
        return RunnerResult("已处理")

    monkeypatch.setattr(runners, "run_subtask", model)

    async def run():
        prior = manager.host()
        host = await new_host(root)
        manager.set_host(host)

        async def main(name, **args):
            result = await asyncio.to_thread(
                tools.execute_tool, f"plugin__{DEV_PROJECTS}__{name}", args, {"id": 1},
                request_approval=lambda *_: None,
            )
            assert result[0], result[1]
            return result[1]

        async def until_settled(pid, *, pending=False):
            async with asyncio.timeout(5):
                while True:
                    data = await host.invoke(tool, {"project_id": pid}, host.binding(tool))
                    assert data["ok"], data
                    # An idle lead can have queued work. The project card must
                    # reflect that work even while the owner is offline.
                    if pending and data["tasks"] and len(outcomes) >= 2:
                        assert data["tasks"][0]["status"] == "queued"
                        assert data["status"] == "running"
                        return data
                    if data["status"] != "running":
                        assert data["status"] == "idle", (data, outcomes)
                        return data
                    await asyncio.sleep(0.03)

        tool = f"plugin__{DEV_PROJECTS}__inspect_project"
        try:
            with storage.database() as db:
                db.execute("INSERT INTO messages(id,content,reply,created_at,archived) VALUES(1,'开始','好','old',0)")
            await enable(host, DEV_PROJECTS)
            a, b = [(await main("create_project", goal=goal, request_id=str(uuid4())))["id"]
                    for goal in ("跟踪前端改版", "评估后端升级")]
            created = (a, b)
            first, second = await asyncio.gather(until_settled(a, pending=True), until_settled(b, pending=True))
            assert all(o["ok"] for o in outcomes), outcomes
            assert len(first["tasks"]) == len(second["tasks"]) == 1
            assert "前端改版" not in calls[b][0] and "后端升级" not in calls[a][0]
            if first["tasks"][0]["id"] > second["tasks"][0]["id"]:
                a, b, first, second = b, a, second, first
            tid = first["tasks"][0]["id"]
            await host.close()
            # Finish while the receiver is offline. Its own SQLite inbox is still on disk.
            claimed = subtasks.claim()
            assert claimed["id"] == tid
            subtasks.finish(tid, claimed["attempt"], "done", result="已核对前端兼容性")
            host = await new_host(root)
            manager.set_host(host)
            async with asyncio.timeout(7):
                while len(calls[a]) < 2:
                    await asyncio.sleep(0.05)
            assert (await until_settled(a))["summary"] == "已经收到任务结果", outcomes
            assert (await until_settled(b, pending=True))["summary"] == ""
            assert len(calls[b]) == 1
            with storage.database() as db:
                assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
                row = db.execute("SELECT owner,payload FROM owned_outbox").fetchone()
            # Losing an acknowledgement must not cause another lead turn.
            receipt = await host.deliver_task(row["owner"], json.loads(row["payload"]))
            assert receipt == {"accepted": True, "status": "done"}
            assert len(calls[a]) == 2
            with storage.database() as db:
                cards = storage.fetch_turn(db, 1)["ui_cards"]
                assert [c["deep_link"] for c in cards] == ["#projects/" + pid for pid in created]
        finally:
            manager.set_host(prior)
            await host.close()

    asyncio.run(run())
