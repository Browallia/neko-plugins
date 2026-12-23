import json

from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure

from .common import call, obj, thinking, usage

PATH = "/messages"


def historical_input(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return obj(value)


def payload(turn, options):
    system, messages = [], []
    for m in turn.messages:
        role, text = m["role"], m.get("content")
        if role == "system":
            system.append(text)
            continue
        if role == "tool":
            role, blocks = (
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": m["tool_call_id"],
                        "content": text,
                    }
                ],
            )
        else:
            blocks = [{"type": "text", "text": text}] if text else []
            for c in m.get("tool_calls", []):
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": c["id"],
                        "name": c["function"]["name"],
                        "input": historical_input(c["function"].get("arguments")),
                    }
                )
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})
    if turn.images:
        user = next(m for m in reversed(messages) if m["role"] == "user")
        user["content"].extend(
            {
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": data},
            }
            for mime, data in turn.encoded_images
        )
    tools = [
        dict(
            name=t["function"]["name"],
            description=t["function"].get("description", ""),
            input_schema=t["function"]["parameters"],
        )
        for t in turn.tools or []
    ]
    return {
        "model": turn.model,
        **(
            {"system": instruction}
            if (instruction := "\n\n".join(filter(None, system)).strip())
            else {}
        ),
        "messages": messages,
        "stream": turn.stream_response,
        "max_tokens": turn.max_output_tokens or options.get("default_max_tokens", 4096),
        **({"tools": tools} if tools and options.get("supports_tools", True) else {}),
    }


def done(reason, calls):
    return RuntimeEvent(
        "done",
        meta={
            "finish_reason": "length"
            if reason == "max_tokens"
            else "tool_calls"
            if calls
            else "stop"
        },
    )


def complete(message):
    calls = []
    for b in message.get("content") or []:
        if b.get("type") == "text":
            yield RuntimeEvent("delta", b["text"])
        elif b.get("type") == "thinking":
            yield thinking(b["thinking"])
        elif b.get("type") == "tool_use":
            calls.append(call(b["id"], b["name"], json.dumps(b.get("input") or {})))
    if calls:
        yield RuntimeEvent("tool_calls", calls)
    u = obj(message.get("usage"))
    if u:
        yield usage(
            u.get("input_tokens"),
            u.get("output_tokens"),
            u.get("cache_read_input_tokens"),
        )
    yield done(message.get("stop_reason"), calls)


async def events(frames):
    calls, initial, inputs, cached, reason = {}, {}, 0, None, None
    async for frame in frames:
        kind = obj(frame).get("type")
        if kind == "error":
            raise RuntimeFailure("上游生成失败")
        if kind == "message_start":
            u = obj(obj(frame.get("message")).get("usage"))
            inputs, cached = u.get("input_tokens", 0), u.get("cache_read_input_tokens")
        elif kind == "content_block_start":
            b = obj(frame.get("content_block"))
            if b.get("type") == "tool_use":
                index = frame.get("index", 0)
                calls[index] = call(b["id"], b["name"], "")
                initial[index] = b.get("input") or {}
        elif kind == "content_block_delta":
            d = obj(frame.get("delta"))
            if d.get("type") == "text_delta":
                yield RuntimeEvent("delta", d["text"])
            elif d.get("type") == "thinking_delta":
                yield thinking(d["thinking"])
            elif d.get("type") == "input_json_delta":
                calls[frame.get("index", 0)]["function"]["arguments"] += (
                    d.get("partial_json") or ""
                )
        elif kind == "message_delta":
            reason = obj(frame.get("delta")).get("stop_reason")
            yield usage(inputs, obj(frame.get("usage")).get("output_tokens"), cached)
        elif kind == "message_stop":
            if calls:
                for index, tc in calls.items():
                    tc["function"]["arguments"] = tc["function"][
                        "arguments"
                    ] or json.dumps(initial[index])
                yield RuntimeEvent("tool_calls", list(calls.values()))
            yield done(reason, calls)
            return
    raise RuntimeFailure("上游流提前结束")
