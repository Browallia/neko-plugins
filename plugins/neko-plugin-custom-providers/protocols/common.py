"""HTTP transport and normalized SSE framing. Never surface response bodies."""

import asyncio
import json
from contextlib import aclosing

import httpx

from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure

from ..auth import headers


def obj(value):
    return value if isinstance(value, dict) else {}


def call(cid, name, arguments):
    return {
        "id": cid,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def thinking(text):
    return RuntimeEvent(
        "step", {"kind": "thinking", "summary": text, "status": "running"}
    )


def usage(inputs, outputs, cached=None):
    return RuntimeEvent(
        "usage",
        (inputs or 0) + (outputs or 0),
        {
            "input_tokens": inputs,
            "output_tokens": outputs,
            "cached_input_tokens": cached,
        },
    )


DONE = object()


async def frames(response):
    parts = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            parts.append(line[5:].lstrip())
        elif not line and parts:
            value = "\n".join(parts)
            if value == "[DONE]":
                yield DONE
                return
            yield json.loads(value)
            parts.clear()
    if parts:
        yield DONE if parts == ["[DONE]"] else json.loads("\n".join(parts))


async def exchange(entry, vault, module, turn):
    try:
        payload = module.payload(turn, entry["protocol_options"])
        async with (
            httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=entry.get("timeout_sec", 180),
            ) as client,
            client.stream(
                "POST",
                entry["base_url"] + module.PATH,
                json=payload,
                headers=headers(entry, vault),
            ) as response,
        ):
            response.raise_for_status()
            if not payload["stream"]:
                for event in module.complete(json.loads(await response.aread())):
                    yield event
                return
            async with (
                aclosing(frames(response)) as source,
                aclosing(module.events(source)) as parsed,
            ):
                async for event in parsed:
                    yield event
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        detail = {
            401: "鉴权失败，请检查密钥",
            403: "鉴权失败，请检查权限",
            404: "上游接口路径不存在",
            429: "上游限流",
        }.get(code, "上游服务异常")
        raise RuntimeFailure(f"{code}: {detail}") from None
    except (
        httpx.HTTPError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
    ) as exc:
        if isinstance(exc, RuntimeFailure):
            raise
        raise RuntimeFailure("上游连接或响应无效") from None


async def stream(entry, vault, module, turn, cancel):
    """Race even the first (possibly stalled) HTTP read against cancellation."""
    waiter = asyncio.create_task(cancel.wait()) if cancel else None
    pending = None
    async with aclosing(exchange(entry, vault, module, turn)) as events:
        try:
            while not cancel or not cancel.is_set():
                pending = asyncio.create_task(anext(events))
                if waiter:
                    await asyncio.wait(
                        (pending, waiter), return_when=asyncio.FIRST_COMPLETED
                    )
                    if waiter.done():
                        raise asyncio.CancelledError
                try:
                    yield await pending
                except StopAsyncIteration:
                    return
            raise asyncio.CancelledError
        finally:
            tasks = [t for t in (pending, waiter) if t]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
