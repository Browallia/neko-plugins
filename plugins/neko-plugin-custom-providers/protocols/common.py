"""HTTP transport and normalized SSE framing. Never surface response bodies."""

import asyncio
import json
from contextlib import aclosing

from neko_plugin_sdk import (
    PluginHttpError,
    PluginHttpStatusError,
    RuntimeEvent,
    RuntimeFailure,
)

from ..auth import headers, network_options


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


async def exchange(entry, vault, module, http, turn, emit):
    try:
        payload = module.payload(turn, entry["protocol_options"])
        async with http.stream(
            "POST",
            entry["base_url"] + module.PATH,
            json=payload,
            headers=headers(entry, vault),
            timeout=entry.get("timeout_sec", 180),
            max_response_bytes=16 * 1024 * 1024,
            **network_options(entry),
        ) as response:
            response.raise_for_status()
            if not payload["stream"]:
                for event in module.complete(await response.json()):
                    await emit(event)
                return
            async with (
                aclosing(frames(response)) as source,
                aclosing(module.events(source)) as parsed,
            ):
                async for event in parsed:
                    await emit(event)
    except PluginHttpStatusError as exc:
        code = exc.status_code
        detail = {
            401: "鉴权失败，请检查密钥",
            403: "鉴权失败，请检查权限",
            404: "上游接口路径不存在",
            429: "上游限流",
        }.get(code, "上游服务异常")
        raise RuntimeFailure(f"{code}: {detail}") from None
    except RuntimeFailure:
        raise
    except (
        PluginHttpError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
    ):
        raise RuntimeFailure("上游连接或响应无效") from None


async def stream(entry, vault, module, http, turn, cancel):
    if cancel is not None and cancel.is_set():
        raise asyncio.CancelledError
    # The managed deadline and HTTP context must enter and exit in the same
    # task, even if the caller advances the generator from different tasks.
    events = asyncio.Queue(maxsize=1)
    reader = asyncio.create_task(exchange(entry, vault, module, http, turn, events.put))

    async def stop_on_cancel():
        await cancel.wait()
        reader.cancel()

    waiter = asyncio.create_task(stop_on_cancel()) if cancel is not None else None
    pending = None
    try:
        while cancel is None or not cancel.is_set():
            if not events.empty():
                yield events.get_nowait()
            elif reader.done():
                reader.result()
                return
            else:
                pending = asyncio.create_task(events.get())
                await asyncio.wait(
                    (pending, reader), return_when=asyncio.FIRST_COMPLETED
                )
                if pending.done() and (cancel is None or not cancel.is_set()):
                    yield pending.result()
                else:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
        raise asyncio.CancelledError
    finally:
        tasks = [task for task in (reader, waiter, pending) if task is not None]
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
