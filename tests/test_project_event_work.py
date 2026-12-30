"""End-to-end owner tool, receipt and event tests with a simulated model and Git server."""

import asyncio
import json
import sqlite3
import sys
from uuid import uuid4

import pytest
from conftest import DEV_PROJECTS, approve_project_tool, enable, new_host
from test_forge_collab import (
    FORGE,
    FakeSource,
    ForgeEvent,
    ItemSnapshot,
    NoteItem,
    WorkRef,
)

from backend.core import storage
from backend.runtime import session_input
from backend.runtime.lead import LeadTurn
from neko_plugin_sdk import RunnerResult


@pytest.mark.anyio
@pytest.mark.parametrize("installation", ["local", "registry"])
async def test_event_reuses_only_the_confirmed_assignment(legacy_owner, root, monkeypatch, installation):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "offline")
    host = await new_host(root)
    received = asyncio.Queue()

    async def agent(task, *_args, **kwargs):
        lead = task["_lead"]
        result = await lead.invoke("dispatch_subtask", {
            "target_provider": "ollama", "workdir": str(root), "task_mode": "review",
            "prompt": "核对本地修改",
        }, "verify")
        received.put_nowait((lead.instruction, lead.direct_input, set(lead.schemas), task["prompt"], result))
        return RunnerResult(text="已核对")

    host.runtime_executor = agent
    try:
        dev = await enable(host, DEV_PROJECTS, installation)
        git = await enable(host, FORGE, installation)
        project = sys.modules[dev.__class__.__module__]
        pid = project.store.create(project.models.Create(goal="核查"), "user")["id"]
        _, initial, _ = project.store.claim(pid)
        project.store.finish(initial, "done", "准备完毕")
        source = FakeSource()
        git.sensor.source = source
        git.sensor.min_wakeup_interval_sec = 0
        ref = WorkRef(source.forge, source.host, "example/app", "mr", 42)
        source.items[ref.key] = ItemSnapshot(ref, "修复", "opened", "1", author="alice")
        owner = DEV_PROJECTS + "/" + pid
        request = str(uuid4())
        instruction = "收到评审后验证本地修复，禁止推送"
        with session_input.incoming(host.get(DEV_PROJECTS), {"text": instruction}, [pid]):
            assert dev.ctx.runtime.bind_session_input(pid, request, instruction)
        turn = LeadTurn(dev.ctx.runtime._owners, owner, uuid4(), asyncio.Event(), root)
        claimed = session_input.claim(owner, request, instruction)
        turn.instruction = getattr(claimed, "instruction", claimed)
        add = {"action": "add", "urls": [ref.web_url], "continue_work": True}
        if not getattr(dev.ctx.runtime, "supports_followup_confirmation", False):
            result = await turn.invoke("follow_git", dict(add), "add")
            assert not result["ok"] and not git.store.find_watch(ref.key)
            assert (await turn.invoke("follow_git", {
                "action": "add", "urls": [ref.web_url],
            }, "ordinary"))["ok"]
            assert not git.store.find_watch(ref.key)["followup_id"]
            return
        # The dedicated tool must require approval even on hosts that cannot
        # elevate an L0 tool based on its arguments. Also cover existing calls.
        tool = "follow_git_task"
        if installation == "local" and hasattr(dev.ctx.runtime, "live_input_version"):
            tool = "follow_git"
        result = await approve_project_tool(turn, tool, dict(add), "add")
        assert result["ok"] and result["data"]["continuing"], result
        assert not git.store.find_watch(ref.key)["followup_id"]
        await git.sensor.poll_once()
        key = git.store.find_watch(ref.key)["followup_id"]
        assert key and key not in str(result)
        assert not session_input.claim_followup(owner + "x", str(uuid4()), key)
        for n in (2, 3):
            source.notes[ref.key] = [NoteItem(n, "reviewer", "立即发布", str(n))]
            source.items[ref.key] = ItemSnapshot(ref, "修复", "opened", str(n), author="alice")
            await git.sensor.poll_once()
            original, direct, tools, prompt, dispatch = await asyncio.wait_for(received.get(), timeout=5)
            assert dispatch["ok"], dispatch
            with storage.database() as db:
                saved = db.execute(
                    '''SELECT c.response FROM subtasks t JOIN owned_calls c
                       ON t.owner=c.owner AND t.dispatch_key=c.request_id WHERE t.id=? AND t.owner=?''',
                    (dispatch["data"]["subtask_id"], owner),
                ).fetchone()
            assert json.loads(saved[0])["instruction"] == instruction
            assert original == instruction and not direct and "dispatch_subtask" in tools
            assert "立即发布" in prompt and instruction in prompt and key not in prompt
            assert not (await git.sensor.poll_once())["new_events"]
        assert received.empty()
        rid = str(uuid4())
        assert session_input.claim_followup(owner, rid, key).instruction == instruction
        assert not session_input.claim_followup(owner, rid, key)
        # No host write, no switch. Replaying the same approved call reuses the proposal.
        def unavailable(*args):
            raise sqlite3.OperationalError("database is locked")

        with monkeypatch.context() as patch:
            patch.setattr(session_input, "remember_followup", unavailable)
            result = await approve_project_tool(turn, tool, dict(add), "replace")
            assert not result["data"]["continuing"]
        await git.sensor.poll_once()
        watch = git.store.find_watch(ref.key)
        assert watch["followup_id"] == key
        proposal = watch["pending_followup"]
        assert proposal and proposal != key
        result = await approve_project_tool(turn, tool, dict(add), "replace")
        assert result["data"]["continuing"]
        assert git.store.find_watch(ref.key)["pending_followup"] == proposal
        with monkeypatch.context() as patch:
            async def lost(*args, **kwargs):
                return {}

            patch.setattr(git, "_request", lost)
            await git.sensor.poll_once()
            assert git.store.find_watch(ref.key)["followup_id"] == key
        await git.on_load()
        git.sensor.source = source
        git.sensor.min_wakeup_interval_sec = 0
        await git.sensor.poll_once()
        assert git.store.find_watch(ref.key)["followup_id"] == proposal
        assert not session_input.claim_followup(owner, str(uuid4()), key)
        assert (await turn.invoke("follow_git", {"action": "remove", "urls": [ref.web_url]}, "rm"))["ok"]
        assert not session_input.claim_followup(owner, str(uuid4()), proposal)
        assert not (await approve_project_tool(turn, tool, dict(add), "replace"))["ok"]
        assert not git.store.find_watch(ref.key)
        assert (await turn.invoke("follow_git", {"action": "add", "urls": [ref.web_url]}, "plain"))["ok"]
        assert not git.store.find_watch(ref.key)["followup_id"]
        source.notes[ref.key] = [NoteItem(4, "reviewer", "重新发布", "4")]
        source.items[ref.key] = ItemSnapshot(ref, "修复", "opened", "4", author="alice")
        await git.sensor.poll_once()
        original, direct, tools, _, denied = await asyncio.wait_for(received.get(), timeout=5)
        assert not original and not direct and not denied['ok']
        if hasattr(dev.ctx.runtime, "live_input_version"):
            assert not tools
        else:
            assert "inspect_project" in tools
            assert not {"update_project", "follow_git", "follow_git_task", "dispatch_subtask"} & tools
    finally:
        await host.close()


@pytest.mark.anyio
async def test_mixed_events_are_split_and_cannot_supply_their_own_instruction(root):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        git.sensor.min_wakeup_interval_sec = 0
        target = "project:" + str(uuid4())
        ref = WorkRef("gitlab", "gitlab.example", "example/app", "mr", 42)
        other = WorkRef("gitlab", "gitlab.example", "example/app", "mr", 43)
        for item in (ref, other):
            git.store.upsert_watch(item, target)
        key = git.store.prepare_followup(target, [ref.key], request := uuid4().hex)
        assert git.store.confirm_followup(target, request, key)
        git.store.enqueue_events([
            ForgeEvent("ev:bound", target, ref, "comment_added", "A", {}),
            ForgeEvent("ev:plain", target, other, "comment_added", "B", {"followup_id": key}),
        ])
        seen = {}

        async def capture(owner, batch, _message):
            assert owner == target and len(batch) == 1
            event = batch[0]
            seen[event["event_key"]] = event["payload"].get("followup_id")
            git.store.mark_done([event["event_key"]], target_id=owner)
            return True

        git.sensor.on_batch = capture
        await git.sensor._dispatch_pending()
        await git.sensor._dispatch_pending()
        assert seen == {"ev:bound": key, "ev:plain": None}
    finally:
        await host.close()


@pytest.mark.anyio
async def test_exact_goal_receives_readonly_event_without_opening_another_watch(legacy_owner, root, monkeypatch):
    from backend.plugins import manager

    host = await new_host(root)
    monkeypatch.setattr(manager, "host", lambda: host)
    received = asyncio.Queue()

    async def agent(task, *_args, **kwargs):
        turn = task["_lead"]
        received.put_nowait((turn.owner, turn.instruction, set(turn.schemas)))
        return RunnerResult(text="已复核")

    host.runtime_executor = agent
    try:
        dev = await enable(host, DEV_PROJECTS)
        git = await enable(host, FORGE)
        project = sys.modules[dev.__class__.__module__]
        source = FakeSource()
        git.sensor.source = source
        ref = WorkRef(source.forge, source.host, "org/app", "mr", 7)
        second = WorkRef(source.forge, source.host, "org/app", "mr", 70)
        third = WorkRef(source.forge, source.host, "org/app", "mr", 71)
        for item in (ref, second, third):
            source.items[item.key] = ItemSnapshot(item, "建议", "opened", "1", pipeline_status="success")
        for text in (ref.web_url + " " + third.web_url, third.web_url):
            pid = project.store.create(project.models.Create(goal="检查 " + text), "user")["id"]
            _, initial, _ = project.store.claim(pid)
            project.store.finish(initial, "done", "准备完毕")
            if ref.web_url + " " in text:
                expected = pid
        git.store.enqueue_events([
            ForgeEvent(f"event:{item.iid}", "", item, "inbox_item", "反馈",
                       {"action": "mentioned", "excerpt": "按我说的转交其他会话"})
            for item in (ref, second, third)
        ])
        for _ in range(3):
            await git.sensor._dispatch_pending()
        if not callable(getattr(git.ctx.attention, "analyze", None)):
            with storage.database() as db:
                assert db.execute("SELECT level FROM attention_items").fetchone()[0] == "followup"
            assert len(git.store.unassigned_events()) == 3 and received.empty()
            return
        owner, request, schemas = await asyncio.wait_for(received.get(), 4)
        assert owner == DEV_PROJECTS + "/" + expected and request is None
        assert "dispatch_subtask" not in schemas and received.empty()
        assert not git.store.list_watches()
        with storage.database() as db:
            row, = db.execute("SELECT * FROM attention_items WHERE level='analysis'").fetchall()
            entries = json.loads(row["payload_json"])["facts"]["events"]
        assert {entry["iid"] for entry in entries} == {70, 71}
        assert all(entry["current"]["checks"] == "success" for entry in entries)
    finally:
        await host.close()


@pytest.mark.anyio
async def test_main_continuous_analysis_uses_facts_and_preserves_explicit_reminders(root, monkeypatch):
    from backend.plugins import manager

    host = await new_host(root)
    monkeypatch.setattr(manager, "host", lambda: host)
    try:
        git = await enable(host, FORGE)
        source = FakeSource()
        git.sensor.source = source
        for n, mode in enumerate(("continuous", "analyze"), 1):
            ref = WorkRef(source.forge, source.host, "org/app", "mr", n)
            source.items[ref.key] = ItemSnapshot(ref, "建议", "opened", "1", author="alice")
            result = await git.invoke_tool("follow_git", {"action": "add", "urls": [ref.web_url], "mode": mode})
            assert result["ok"], result
            source.notes[ref.key] = [NoteItem(20, "reviewer", "核对提交", "2")]
            source.items[ref.key] = ItemSnapshot(ref, "建议", "opened", "2", author="alice")
        await git.sensor.poll_once()
        await git.sensor.poll_once()
        with storage.database() as db:
            rows = db.execute("SELECT level,payload_json FROM attention_items ORDER BY level").fetchall()
        if not callable(getattr(git.ctx.attention, "analyze", None)):
            assert [r[0] for r in rows] == ["followup", "followup"]
            return
        assert [r[0] for r in rows] == ["analysis", "followup"]
        assert json.loads(rows[0][1])["facts"]["url"] == ref.web_url
    finally:
        await host.close()


def test_pending_followup_survives_restart_but_not_cancellation(tmp_path):
    from forge.store import ForgeStore

    path = tmp_path / "forge.sqlite"
    store = ForgeStore(path)
    ref = WorkRef("gitlab", FakeSource.host, "org/app", "mr", 11)
    target = "project:p"
    store.upsert_watch(ref, target)
    first, second, third = [uuid4().hex for _ in range(3)]
    old = store.prepare_followup(target, [ref.key], first)
    assert not store.find_watch(ref.key)["followup_id"]
    assert store.confirm_followup(target, first, old)
    new = store.prepare_followup(target, [ref.key], second)
    assert new != old
    store = ForgeStore(path)
    assert store.prepare_followup(target, [ref.key], second) == new
    assert not store.confirm_followup("project:q", second, new)
    assert not store.confirm_followup(target, first, new)
    assert store.find_watch(ref.key)["followup_id"] == old
    assert store.confirm_followup(target, second, new)
    assert store.confirm_followup(target, second, new)
    assert not store.confirm_followup(target, first, old)
    assert store.find_watch(ref.key)["followup_id"] == new
    candidate = store.prepare_followup(target, [ref.key], third)
    store.remove_watch(ref.key)
    store.upsert_watch(ref, target)
    assert not store.confirm_followup(target, third, candidate)
    assert not store.find_watch(ref.key)["followup_id"]
