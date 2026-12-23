import json

from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure

from .common import call, thinking, usage

PATH = "/messages"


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
                        "input": json.loads(c["function"]["arguments"]),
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
        "system": "\n\n".join(system),
        "messages": messages,
        "stream": True,
        "max_tokens": turn.max_output_tokens or options.get("default_max_tokens", 4096),
        **({"tools": tools} if tools and options.get("supports_tools", True) else {}),
    }


async def events(frames):
    calls, inputs, reason = {}, 0, None
    async for frame in frames:
        kind = frame["type"]
        if kind == "message_start":
            inputs = frame["message"].get("usage", {}).get("input_tokens", 0)
        elif (
            kind == "content_block_start"
            and frame["content_block"]["type"] == "tool_use"
        ):
            b = frame["content_block"]
            calls[frame["index"]] = call(b["id"], b["name"], "")
        elif kind == "content_block_delta":
            d = frame["delta"]
            if d["type"] == "text_delta":
                yield RuntimeEvent("delta", d["text"])
            elif d["type"] == "thinking_delta":
                yield thinking(d["thinking"])
            elif d["type"] == "input_json_delta":
                calls[frame["index"]]["function"]["arguments"] += d["partial_json"]
        elif kind == "message_delta":
            reason = frame["delta"].get("stop_reason")
            yield usage(inputs, frame.get("usage", {}).get("output_tokens"))
        elif kind == "message_stop":
            if calls:
                for tc in calls.values():
                    tc["function"]["arguments"] = tc["function"]["arguments"] or "{}"
                yield RuntimeEvent("tool_calls", list(calls.values()))
            yield RuntimeEvent(
                "done",
                meta={
                    "finish_reason": {
                        "tool_use": "tool_calls",
                        "max_tokens": "length",
                    }.get(reason, "stop")
                },
            )
            return
    raise RuntimeFailure("上游流提前结束")
