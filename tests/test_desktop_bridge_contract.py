"""Unit checks for the bridge wire contract, without loading a plugin package."""

import asyncio
import importlib.util
from pathlib import Path

import httpx
import pytest


def bridge_module():
    path = Path(__file__).resolve().parents[1] / "plugins/neko-plugin-dev-projects/projects/desktop_bridge.py"
    spec = importlib.util.spec_from_file_location("isolated_desktop_bridge_contract", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_legacy_idle_feed_falls_back_while_interactive_wait_and_409_reason_are_guarded(monkeypatch):
    bridge = bridge_module()
    monkeypatch.setattr(bridge, "studio_endpoint", lambda _: ("http://127.0.0.1", "test-token"))
    calls = []

    async def send_waiting(_client, request, **_kwargs):
        calls.append(request.method)
        return httpx.Response(200, json={"threadId": "thread", "status": "waitingOnApproval", "messages": []})

    monkeypatch.setattr(httpx.AsyncClient, "send", send_waiting)
    result = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), None, None,
    ))
    assert "等待审批" in result.error
    assert calls == ["GET"]

    calls.clear()
    async def send_409(_client, request, **_kwargs):
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"threadId": "thread", "status": "idle", "messages": []})
        return httpx.Response(409, json={"error": "主对话运行中或暂不可用，空闲后可发送。"})

    monkeypatch.setattr(httpx.AsyncClient, "send", send_409)
    conflict = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), None, None,
    ))
    assert "HTTP 409" in conflict.error and "空闲后可发送" in conflict.error

    calls.clear()
    async def send_legacy_ok(_client, request, **_kwargs):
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

    monkeypatch.setattr(httpx.AsyncClient, "send", send_legacy_ok)
    ok = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), None, None,
    ))
    assert ok.text == "legacy reply"


def test_only_receipt_turn_is_returned_when_identical_messages_interleave(monkeypatch):
    bridge = bridge_module()
    monkeypatch.setattr(bridge, "studio_endpoint", lambda _: ("http://127.0.0.1", "test-token"))
    calls = []
    deltas = []

    async def send(_client, request, **_kwargs):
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

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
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
def test_receipt_must_identify_the_same_thread_request_and_turn(monkeypatch, change):
    bridge = bridge_module()
    monkeypatch.setattr(bridge, "studio_endpoint", lambda _: ("http://127.0.0.1", "test-token"))
    calls = []
    receipt = {"sent": True, "threadId": "thread", "requestId": "request", "turnId": "turn"}
    receipt.update(change)

    async def send(_client, request, **_kwargs):
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"threadId": "thread", "messageTurnIds": True, "messages": []})
        return httpx.Response(200, json=receipt)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    result = asyncio.run(bridge.send_anchor_turn(
        {"id": "project", "anchor_thread_id": "thread"},
        {"reply_to": None, "text": "hello", "request_id": "request"},
        asyncio.Event(), None, None,
    ))
    assert "状态未知" in result.error
    assert [request.method for request in calls] == ["GET", "POST"]
    assert calls[1].read() == b'{"text":"hello","requestId":"request"}'


@pytest.mark.parametrize("status", ["idle", "waitingOnApproval", "waitingOnUserInput"])
def test_fast_turn_without_final_reply_is_bounded(monkeypatch, status):
    bridge = bridge_module()
    monkeypatch.setattr(bridge, "studio_endpoint", lambda _: ("http://127.0.0.1", "test-token"))
    monkeypatch.setattr(bridge.config, "SUBTASK_TIMEOUT", 0)
    deltas = []
    calls = []

    async def send(_client, request, **_kwargs):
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

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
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
