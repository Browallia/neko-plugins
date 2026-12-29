"""Host integration with only the model response replaced. No external CLI or service."""

import asyncio
import json
from uuid import uuid4

import httpx
from conftest import DEV_PROJECTS, enable, new_host, wait_for_approval
from fastapi import FastAPI

from backend.agent import tools
from backend.api.plugins import router
from backend.core import config, storage
from backend.plugins import manager
from backend.runtime import runners, subtasks
from backend.safety.broker import get_approval_broker
from backend.safety.policy import SafetyContext, safety_context
from neko_plugin_sdk import RunnerResult


def test_two_projects_recover_results_only_in_the_correct_conversation(root, monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    from backend.runtime import owned_tasks

    monkeypatch.setattr(owned_tasks, "_POLL", 0.05)
    calls = {}
    instructions = {}
    outcomes = []

    async def model(task, messages, progress, cancel, **kwargs):
        lead = task["_lead"]
        history = calls.setdefault(lead.subject, [])
        history.append(str(messages))
        if len(history) == 1:
            instructions[lead.subject] = lead.instruction
            assert lead.instruction
            response = await lead.invoke("dispatch_subtask", {
                "target_provider": "ollama", "prompt": "检查项目资料", "task_mode": "review",
            }, "inspect")
        else:
            # A host receipt can carry the original user instruction, never a
            # different owner's instruction or new authority from result text.
            assert lead.instruction == instructions[lead.subject]
            cross_project = await lead.invoke("inspect_project", {
                "project_id": next(pid for pid in calls if pid != lead.subject),
            }, "wrong-project")
            assert not cross_project["ok"]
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
            with safety_context(SafetyContext(message_id=1, user_message_id=1)):
                result = await asyncio.to_thread(
                    tools.execute_tool, f"plugin__{DEV_PROJECTS}__{name}", args, {"id": 1},
                    request_approval=lambda *_: None,
                )
            assert result[0], result[1]
            return result[1]

        app = FastAPI()
        app.include_router(router)

        async def until_settled(pid, *, pending=False):
            # Only the workbench exposes active/queued. The model callback
            # can return before the worker has committed its reply.
            async with asyncio.timeout(5), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost"
            ) as client:
                while True:
                    data = await host.invoke(tool, {"project_id": pid}, host.binding(tool))
                    assert data["ok"], data
                    if pending and len(outcomes) < 2:
                        await asyncio.sleep(0.03)
                        continue
                    room = await client.get(f"/api/plugins/{DEV_PROJECTS}/api/projects/{pid}")
                    room.raise_for_status()
                    state = room.json()
                    if state["active"] or state["queued"]:
                        await asyncio.sleep(0.03)
                        continue
                    # An idle lead can have queued work. The project card must
                    # reflect that work even while the owner is offline.
                    if pending and data["tasks"]:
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
            assert claimed and claimed["id"] == tid
            subtasks.finish(tid, claimed["attempt"], "done", result="已核对前端兼容性")
            host = await new_host(root)
            manager.set_host(host)
            # v1.8.1 applies L1 approvals to owner tools too. Resolve the
            # real host approval instead of bypassing checks or downgrading writes.
            approval = await wait_for_approval(f"plugin__{DEV_PROJECTS}__update_project", f"lead:{DEV_PROJECTS}/{a}")
            assert approval["risk_level"] == "L1"
            pending = await host.invoke(tool, {"project_id": a}, host.binding(tool))
            assert pending["summary"] == "" and pending["revision"] == 1
            approved = await asyncio.to_thread(get_approval_broker().resolve, approval["id"], "once")
            assert approved["status"] == "approved"
            assert (await until_settled(a))["summary"] == "已经收到任务结果", outcomes
            assert len(outcomes) == 3 and all(o["ok"] for o in outcomes), outcomes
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


def test_project_discovers_and_dispatches_multiple_repos(root, monkeypatch):
    import subprocess
    from pathlib import Path

    from backend.runtime import subtask_workspaces

    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    parent = root.resolve() / "MixCode"
    repos = [parent / "web", root.resolve() / "sdk"]
    bases = {}
    for repo in repos:
        repo.mkdir(parents=True)

        def git(*args, repo=repo):
            return subprocess.check_output(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgSign=false", *args], cwd=repo, text=True,
            ).strip()

        git("init", "-b", "main")
        (repo / "app").write_text(repo.name)
        git("add", "app")
        git("commit", "-m", "initial")
        git("branch", "develop")
        bases[repo] = git("rev-parse", "develop")
        (repo / "app").write_text("main only")
        git("commit", "-am", "advance main")
        (repo / "app").write_text("local edits")
    tasks = [*repos, repos[0]]  # The host serializes writes to the same repo/base.
    results = []
    finished = asyncio.Event()

    async def model(task, messages, progress, cancel, **kwargs):
        lead = task["_lead"]
        try:
            for i, repo in enumerate(tasks):
                results.append(await lead.invoke("inspect_project", {
                    "workdir": str(parent if i == 0 else repo),
                }, f"inspect-{i}"))
                results.append(await lead.invoke("dispatch_subtask", {
                    "prompt": "开发", "task_kind": "code", "workdir": str(repo),
                    "base_ref": "develop", "target_provider": "ollama",
                }, f"dev-{i}"))
        finally:
            finished.set()
        return RunnerResult("已派发")

    monkeypatch.setattr(runners, "run_subtask", model)

    async def run():
        prior = manager.host()
        host = await new_host(root)
        manager.set_host(host)
        try:
            await enable(host, DEV_PROJECTS)
            # The second repo is outside the only configured directory.
            with safety_context(SafetyContext(message_id=1, user_message_id=1)):
                ok, created, _, _ = await asyncio.to_thread(
                    tools.execute_tool, f"plugin__{DEV_PROJECTS}__create_project",
                    {"goal": "跨仓开发", "workdirs": [str(parent)]}, {"id": 1},
                    request_approval=lambda *_: None,
                )
            assert ok, created
            await asyncio.wait_for(finished.wait(), timeout=10)
            assert len(results) == 2 * len(tasks) and all(r["ok"] for r in results), results
            trees = set()
            for i, repo in enumerate(tasks):
                info = results[i * 2]["data"]["repositories"][0]
                assert info["workdir"] == str(repo) and info["dirty"] and info["branch"] == "main"
                if i:
                    assert "develop" in info["branches"]
                tid = results[i * 2 + 1]["data"]["subtask_id"]
                if i == 2:
                    assert subtasks.claim() is None
                    with storage.database() as db:
                        waiting = db.execute("SELECT status FROM subtasks WHERE id=?", (tid,)).fetchone()
                    assert waiting["status"] == "queued"
                    first = results[1]["data"]
                    subtasks.finish(first["subtask_id"], first["attempt"], "done", result="已验证")
                row = subtasks.claim()
                assert row and row["id"] == tid
                binding = subtask_workspaces.activate(row, lambda *a: None)
                tree = Path(row["workdir"])
                assert tree != repo and (tree / "app").read_text() == repo.name
                assert binding["base_sha"] == bases[repo] != info["head"]
                (tree / "app").write_text(f"task {tid}")
                assert (repo / "app").read_text() == "local edits"
                trees.add(tree)
            assert len(trees) == len(tasks)
        finally:
            manager.set_host(prior)
            await host.close()

    asyncio.run(run())
