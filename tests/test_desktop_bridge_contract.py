"""Unit checks for the bridge wire contract, without loading a plugin package."""

import asyncio
import importlib
from types import SimpleNamespace

import httpx
import pytest
from conftest import DEV_PROJECTS, REPO, mock_outbound

from backend.plugins.outbound_http import PluginHttpClient
from backend.plugins.sdk import RuntimeExecutionPort
from neko_plugin_sdk import RunnerResult


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO))
    bridge = importlib.import_module(f"plugins.{DEV_PROJECTS}.projects.desktop_bridge")
    ctx = SimpleNamespace(
        http=PluginHttpClient(["network:loopback"]),
        runtime=SimpleNamespace(subtask_timeout=0),
    )
    monkeypatch.setattr(bridge, "host", SimpleNamespace(ctx=ctx))
    monkeypatch.setattr(bridge, "studio_endpoint", lambda _: ("http://127.0.0.1", "test-token"))
    return bridge


@pytest.mark.parametrize(
    ("result", "status"),
    [
        (RunnerResult("received", meta={"thread_id": "native"}), "done"),
        (RunnerResult("wrong session", meta={"thread_id": "another"}), "failed"),
        (RunnerResult(None, error="resume denied"), "failed"),
    ],
)
def test_native_thread_turn_requires_original_session_without_squad_http(
    bridge, tmp_path, result, status
):
    calls = []

    async def run(task, history, progress, cancel, *, on_session, **kwargs):
        calls.append(task)
        assert task["main"] and task["task_mode"] == "review"
        assert task["native_session_id"] == "native" and task["require_session"]
        assert task["target_provider"] == "codex" and task["workdir"] == str(tmp_path)
        assert history == [{"role": "user", "content": "review"}]
        await on_session("native")
        return result

    bridge.host.ctx.runtime = RuntimeExecutionPort(executor=run)
    bridge.host.ctx.http = None
    outcome = asyncio.run(bridge.send_thread_turn("native", "review", str(tmp_path)))
    assert outcome == status
    assert len(calls) == 1


def test_legacy_idle_feed_falls_back_while_interactive_wait_and_409_reason_are_guarded(bridge, monkeypatch):
    calls = []

    async def send_waiting(request):
        calls.append(request.method)
        return httpx.Response(200, json={"threadId": "thread", "status": "waitingOnApproval", "messages": []})

    mock_outbound(monkeypatch, bridge.host.ctx.http, send_waiting)
    result = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), None, None,
    ))
    assert "等待审批" in result.error
    assert calls == ["GET"]

    calls.clear()
    async def send_409(request):
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"threadId": "thread", "status": "idle", "messages": []})
        return httpx.Response(409, json={"error": "主对话运行中或暂不可用，空闲后可发送。"})

    mock_outbound(monkeypatch, bridge.host.ctx.http, send_409)
    conflict = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), None, None,
    ))
    assert "HTTP 409" in conflict.error and "空闲后可发送" in conflict.error

    calls.clear()
    async def send_legacy_ok(request):
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(200, json={"threadId": "thread", "status": "idle", "messages": [{"id": "m0", "role": "assistant", "text": "old"}]})
        if request.method == "POST":
            return httpx.Response(200, json={"sent": True, "threadId": "thread", "requestId": "request", "turnId": "t-legacy"})
        return httpx.Response(200, json={"threadId": "thread", "status": "idle", "messages": [
            {"id": "m0", "role": "assistant", "text": "old"},
            {"id": "u1", "role": "user", "text": "hello"},
            {"id": "a1", "role": "assistant", "text": "legacy reply", "phase": "final_answer"},
        ]})

    mock_outbound(monkeypatch, bridge.host.ctx.http, send_legacy_ok)
    ok = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), None, None,
    ))
    assert ok.text == "legacy reply"


def test_only_receipt_turn_is_returned_when_identical_messages_interleave(bridge, monkeypatch):
    calls = []
    deltas = []

    async def send(request):
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(200, json={"threadId": "thread", "messageTurnIds": True, "messages": []})
        if request.method == "POST":
            return httpx.Response(200, json={"sent": True, "threadId": "thread", "requestId": "request", "turnId": "ours"})
        return httpx.Response(200, json={"threadId": "thread", "status": "idle", "messages": [
            {"id": "u1", "turnId": "ours", "role": "user", "text": "hello"},
            {"id": "u2", "turnId": "other", "role": "user", "text": "hello"},
            {"id": "a2", "turnId": "other", "role": "assistant", "text": "wrong", "phase": "final_answer"},
            {"id": "a1", "turnId": "ours", "role": "assistant", "text": "right", "phase": "final_answer"},
        ]})

    async def delta(value):
        deltas.append(value)

    mock_outbound(monkeypatch, bridge.host.ctx.http, send)
    result = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), delta, None,
    ))
    assert result.text == "right"
    assert deltas == ["right"]


@pytest.mark.parametrize(
    "change",
    [
        {"sent": False},
        {"threadId": "other"},
        {"requestId": "other"},
        {"turnId": ""},
        {"requestId": None},
    ],
)
def test_receipt_must_identify_the_same_thread_request_and_turn(bridge, monkeypatch, change):
    calls = []
    receipt = {"sent": True, "threadId": "thread", "requestId": "request", "turnId": "turn"}
    receipt.update(change)

    async def send(request):
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"threadId": "thread", "messageTurnIds": True, "messages": []})
        return httpx.Response(200, json=receipt)

    mock_outbound(monkeypatch, bridge.host.ctx.http, send)
    result = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), None, None,
    ))
    assert "状态未知" in result.error
    assert [request.method for request in calls] == ["GET", "POST"]
    assert calls[1].read() == b'{"text":"hello","requestId":"request"}'


@pytest.mark.parametrize("status", ["idle", "waitingOnApproval", "waitingOnUserInput"])
def test_fast_turn_without_final_reply_is_bounded(bridge, monkeypatch, status):
    deltas = []
    calls = []

    async def send(request):
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(200, json={"threadId": "thread", "messageTurnIds": True, "messages": []})
        if request.method == "POST":
            return httpx.Response(200, json={"sent": True, "threadId": "thread", "requestId": "request", "turnId": "turn"})
        assert len(calls) <= 5, "terminal turn polled indefinitely"
        return httpx.Response(200, json={"threadId": "thread", "status": status, "messages": [
            {"id": "user", "turnId": "turn", "role": "user", "text": "hello"},
            {"id": "assistant", "turnId": "turn", "role": "assistant", "text": "working", "phase": "commentary"},
        ]})

    async def delta(text):
        deltas.append(text)

    mock_outbound(monkeypatch, bridge.host.ctx.http, send)
    result = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), delta, None,
    ))
    assert result.text is None
    if status == "idle":
        assert result.error == "桌面主会话已结束但未返回文本回复。"
        assert len(calls) == 5
    else:
        assert "审批或交互确认" in result.error
        assert len(calls) == 3
    assert deltas == []
