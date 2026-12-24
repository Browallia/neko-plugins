import asyncio
import json
import secrets

import httpx
import pytest
from conftest import enable, new_host
from test_custom_providers import PLUGIN, entry, mock_client

from backend.agent.runtime_chat import stream_round
from backend.runtime.adapters.base import RuntimeFailure, RuntimeTurn
from backend.runtime.provider_registry import registry


@pytest.mark.parametrize(
    "protocol", ["openai-chat", "openai-responses", "anthropic-messages"]
)
def test_tool_rounds(root, monkeypatch, protocol):
    credential = secrets.token_urlsafe(16)

    def handler(req):
        body = json.loads(req.content)
        if protocol == "openai-chat":
            assert (
                req.url.path.endswith("/chat/completions")
                and body["messages"][-1]["role"] == "tool"
            )

            def frame(delta, reason=None):
                return {"choices": [{"delta": delta, "finish_reason": reason}]}

            frames = [
                frame({"content": "hello", "reasoning_content": "thinking"}),
                frame(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "c",
                                "function": {"name": "check", "arguments": "{"},
                            }
                        ]
                    }
                ),
                frame(
                    {"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]},
                    "tool_calls",
                ),
                {"usage": {"prompt_tokens": 2, "completion_tokens": 1}},
            ]
        elif protocol == "openai-responses":
            assert (
                req.url.path.endswith("/responses")
                and body["instructions"] == "sys"
                and body["reasoning"]["effort"] == "high"
            )
            assert [m["type"] for m in body["input"] if "type" in m][-2:] == [
                "function_call",
                "function_call_output",
            ]
            frames = [
                {"type": "response.output_text.delta", "delta": "hello"},
                {"type": "response.reasoning_summary_text.delta", "delta": "thinking"},
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "function_call",
                        "call_id": "c",
                        "name": "check",
                        "arguments": "{}",
                    },
                },
                {
                    "type": "response.completed",
                    "response": {"usage": {"input_tokens": 2, "output_tokens": 1}},
                },
            ]
        else:
            assert (
                req.url.path.endswith("/messages")
                and req.headers["x-api-key"] == credential
                and "anthropic-version" in req.headers
            )
            assert (
                body["messages"][-1]["content"][0]["type"] == "tool_result"
                and body["tools"][0]["input_schema"]["type"] == "object"
            )
            frames = [
                {"type": "message_start", "message": {"usage": {"input_tokens": 2}}},
                {
                    "type": "content_block_delta",
                    "delta": {"type": "thinking_delta", "thinking": "thinking"},
                },
                {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "hello"},
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "tool_use", "id": "c", "name": "check"},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": "{}"},
                },
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 1},
                },
                {"type": "message_stop"},
            ]
        if "round-two-result" in str(body):
            if protocol == "openai-chat":
                assert body["messages"][-1]["tool_call_id"] == "c"
                frames = [frame({"content": "verified"}, "stop")]
            elif protocol == "openai-responses":
                assert body["input"][-1]["call_id"] == "c"
                frames = [
                    {"type": "response.output_text.delta", "delta": "verified"},
                    frames[-1],
                ]
            else:
                assert body["messages"][-1]["content"][0]["tool_use_id"] == "c"
                frames = [
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": "verified"},
                    },
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                    {"type": "message_stop"},
                ]
        return httpx.Response(
            200, text="".join("data: " + json.dumps(f) + "\n\n" for f in frames)
        )

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(monkeypatch, plugin, handler)
            ref = "provider_my-gateway_api_key"
            await plugin.ctx.secret_vault.set(ref, credential)
            await plugin._save(
                [entry(protocol, auth={"type": "api_key", "secret_name": ref})]
            )
            r = registry.get("my-gateway")
            messages = [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "test"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "prev",
                            "type": "function",
                            "function": {"name": "check", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "prev", "content": "result"},
            ]
            turn = RuntimeTurn(
                messages,
                model="sample",
                effort="high",
                tools=[
                    {
                        "type": "function",
                        "function": {"name": "check", "parameters": {"type": "object"}},
                    }
                ],
            )
            result = {ev.kind: ev for ev in [ev async for ev in r.adapter.stream(turn)]}
            assert result["tool_calls"].value[0]["function"] == {
                "name": "check",
                "arguments": "{}",
            }
            assert (
                result["delta"].value == "hello"
                and result["step"].value["kind"] == "thinking"
            )
            assert (
                result["usage"].value == 3
                and result["done"].meta["finish_reason"] == "tool_calls"
            )

            # Exercise the synchronous main-chat bridge on a separate event loop as in production.
            def main_round():
                return list(
                    stream_round(
                        "my-gateway", "sample", messages, turn.tools, effort="high"
                    )
                )[-1]["round_end"]

            first = await asyncio.to_thread(main_round)
            assert first["tool_calls"][0]["function"]["name"] == "check"
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "content": first["content"],
                        "tool_calls": first["tool_calls"],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "c",
                        "content": "round-two-result",
                    },
                ]
            )
            final = await asyncio.to_thread(main_round)
            assert final["content"] == "verified" and final["finish_reason"] == "stop"
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("status", [401, 500])
def test_sanitized_errors(root, monkeypatch, status):
    secret = secrets.token_urlsafe(16)

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(monkeypatch, plugin, lambda req: httpx.Response(status, text=secret))
            await plugin._save([entry()])
            with pytest.raises(RuntimeFailure, match=str(status)) as caught:
                async for _ in registry.get("my-gateway").adapter.stream(
                    RuntimeTurn([], model="sample")
                ):
                    pass
            assert secret not in str(caught.value)
        finally:
            await manager.close()

    asyncio.run(run())


def test_stalled_stream_cancels_and_closes_transport(root, monkeypatch):
    async def run():
        manager = await new_host(root)
        started, closed = asyncio.Event(), asyncio.Event()

        class Stalled(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                await asyncio.Event().wait()
                yield b""

            async def aclose(self):
                closed.set()

        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(monkeypatch, plugin, lambda req: httpx.Response(200, stream=Stalled()))
            await plugin._save([entry()])
            cancel = asyncio.Event()
            stream = registry.get("my-gateway").adapter.stream(
                RuntimeTurn([], model="sample"), cancel
            )
            read = asyncio.create_task(anext(stream))
            await asyncio.wait_for(started.wait(), 1)
            cancel.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(read, 1)
            await stream.aclose()
            assert closed.is_set()
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("finish", ["deadline", "close", "cancel"])
def test_stream_can_resume_in_another_task_and_closes_after_first_frame(root, monkeypatch, finish):
    async def run():
        manager = await new_host(root)
        closed = asyncio.Event()

        class StalledAfterFrame(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\r\n\r\n'
                await asyncio.Future()

            async def aclose(self):
                closed.set()

        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(monkeypatch, plugin, lambda _: httpx.Response(200, stream=StalledAfterFrame()))
            await plugin._save([entry(timeout_sec=1)])
            cancel = asyncio.Event()
            stream = registry.get("my-gateway").adapter.stream(RuntimeTurn([], model="sample"), cancel)
            first = await asyncio.wait_for(anext(stream), 1)
            assert first.kind == "delta" and first.value == "hello"
            if finish == "deadline":
                with pytest.raises(RuntimeFailure, match="上游连接或响应无效"):
                    await asyncio.wait_for(anext(stream), 2)
            elif finish == "cancel":
                cancel.set()
                # Cancel the transport even before the consumer asks for another event.
                await asyncio.wait_for(closed.wait(), 1)
                with pytest.raises(asyncio.CancelledError):
                    await anext(stream)
            await stream.aclose()
            assert closed.is_set()
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "protocol", ["openai-chat", "openai-responses", "anthropic-messages"]
)
def test_nullable_compatibility_frames(root, monkeypatch, protocol):
    def handler(req):
        payload = json.loads(req.content)
        assert "instructions" not in payload and "system" not in payload
        if protocol == "openai-chat":
            frames = [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "id": "c",
                                        "function": {
                                            "name": "check",
                                            "arguments": "{}",
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [{"delta": None}],
                    "usage": {"prompt_tokens_details": None},
                },
            ]
        elif protocol == "openai-responses":
            frames = [
                {},
                {"type": "response.output_item.done", "item": None},
                {
                    "type": "response.output_item.added",
                    "item": {
                        "id": "i2",
                        "type": "function_call",
                        "call_id": "c2",
                        "name": "check",
                        "arguments": "",
                    },
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "i2",
                    "delta": "{}",
                },
                {
                    "type": "response.completed",
                    "response": {
                        "usage": {"input_tokens_details": None},
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "c",
                                "name": "check",
                                "arguments": "{}",
                            }
                        ],
                    },
                },
            ]
        else:
            frames = [
                {"type": "message_start", "message": {"usage": None}},
                {
                    "type": "message_start",
                    "message": {"usage": {"cache_read_input_tokens": 7}},
                },
                {"type": "content_block_delta", "delta": None},
                {
                    "type": "content_block_start",
                    "content_block": {"type": "tool_use", "id": "c", "name": "check"},
                },
                {"type": "message_delta", "delta": None, "usage": None},
                {"type": "message_stop"},
            ]
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(f)}\n\n" for f in frames)
            + "data: [DONE]\n\n",
        )

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(monkeypatch, plugin, handler)
            await plugin._save([entry(protocol)])
            turn = RuntimeTurn([{"role": "user", "content": "test"}])
            result = {
                ev.kind: ev
                async for ev in registry.get_adapter("my-gateway").stream(turn)
            }
            assert result["tool_calls"].value[0]["function"]["arguments"] == "{}"
            assert result["done"].meta["finish_reason"] == "tool_calls"
            if protocol == "openai-responses":
                assert [tc["id"] for tc in result["tool_calls"].value] == ["c", "c2"]
            if protocol == "anthropic-messages":
                assert result["usage"].meta["cached_input_tokens"] == 7
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("protocol", ["openai-responses", "anthropic-messages"])
def test_nonstream_history_and_tool_results(root, monkeypatch, protocol):
    def handler(req):
        body = json.loads(req.content)
        assert body["stream"] is False
        if protocol == "anthropic-messages":
            assert [b["input"] for b in body["messages"][1]["content"]] == [
                {},
                {},
                {"count": 2},
            ]
            data = {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "c",
                        "name": "check",
                        "input": {"ok": True},
                    }
                ]
            }
        else:
            data = {
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "c",
                        "name": "check",
                        "arguments": '{"ok": true}',
                    }
                ]
            }
        return httpx.Response(200, json=data)

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(monkeypatch, plugin, handler)
            await plugin._save([entry(protocol)])
            history = [
                {"role": "user", "content": "test"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": str(i),
                            "function": {"name": "history", "arguments": value},
                        }
                        for i, value in enumerate(("", "invalid", {"count": 2}))
                    ],
                },
            ]
            turn = RuntimeTurn(history, stream_response=False)
            result = {
                ev.kind: ev
                async for ev in registry.get_adapter("my-gateway").stream(turn)
            }
            assert json.loads(
                result["tool_calls"].value[0]["function"]["arguments"]
            ) == {"ok": True}
            assert result["done"].meta["finish_reason"] == "tool_calls"
        finally:
            await manager.close()

    asyncio.run(run())


def test_failed_response_reports_generation_failure(root, monkeypatch):
    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(
                monkeypatch,
                plugin,
                lambda _: httpx.Response(
                    200, text='data: {"type":"response.failed"}\n\n'
                ),
            )
            await plugin._save([entry("openai-responses")])
            with pytest.raises(RuntimeFailure, match="上游生成失败"):
                async for _ in registry.get_adapter("my-gateway").stream(
                    RuntimeTurn([])
                ):
                    pass
        finally:
            await manager.close()

    asyncio.run(run())
