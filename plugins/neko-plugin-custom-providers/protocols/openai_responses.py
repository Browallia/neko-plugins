from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure

from .common import call, obj, thinking, usage

PATH = "/responses"


def payload(turn, options):
    instructions, items = [], []
    for m in turn.messages:
        role, text = m["role"], m.get("content")
        if role == "system":
            instructions.append(text)
        elif role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": m["tool_call_id"],
                    "output": text,
                }
            )
        else:
            if text:
                items.append({"role": role, "content": text})
            for c in m.get("tool_calls", []):
                items.append(
                    {"type": "function_call", "call_id": c["id"], **c["function"]}
                )
    if turn.images:
        user = next(m for m in reversed(items) if m.get("role") == "user")
        user["content"] = [
            {"type": "input_text", "text": user["content"]},
            *[
                {"type": "input_image", "image_url": f"data:{mime};base64,{data}"}
                for mime, data in turn.encoded_images
            ],
        ]
    return {
        "model": turn.model,
        **(
            {"instructions": text}
            if (text := "\n\n".join(filter(None, instructions)).strip())
            else {}
        ),
        "input": items,
        "stream": turn.stream_response,
        **({"reasoning": {"effort": turn.effort}} if turn.effort else {}),
        **(
            {"tools": [{"type": "function", **t["function"]} for t in turn.tools]}
            if turn.tools and options.get("supports_tools", True)
            else {}
        ),
    }


def function_call(item):
    cid, name, args = (item.get(key) for key in ("call_id", "name", "arguments"))
    if not cid or not name or not all(isinstance(v, str) for v in (cid, name, args)):
        raise RuntimeFailure("上游工具调用无效")
    return call(cid, name, args or "{}")


def finish(response, items, incomplete=False):
    if response.get("error") or response.get("status") == "failed":
        raise RuntimeFailure("上游生成失败")
    u = obj(response.get("usage"))
    if u:
        yield usage(
            u.get("input_tokens"),
            u.get("output_tokens"),
            obj(u.get("input_tokens_details")).get("cached_tokens"),
        )
    # Prefer authoritative terminal output when both it and SSE fragments exist.
    calls = {}
    for item in response.get("output") or []:
        if obj(item).get("type") == "function_call":
            tc = function_call(item)
            calls[tc["id"]] = tc
    for item in items:
        if item.get("call_id") not in calls:
            tc = function_call(item)
            calls[tc["id"]] = tc
    if calls:
        yield RuntimeEvent("tool_calls", list(calls.values()))
    reason = (
        "length"
        if incomplete or response.get("status") == "incomplete"
        else "tool_calls"
        if calls
        else "stop"
    )
    yield RuntimeEvent("done", meta={"finish_reason": reason})


def complete(response):
    for item in response.get("output") or []:
        for part in item.get("content") or []:
            if part.get("type") == "output_text":
                yield RuntimeEvent("delta", part["text"])
    yield from finish(response, ())


async def events(frames):
    items = {}
    async for frame in frames:
        kind = obj(frame).get("type")
        if kind in ("response.failed", "error"):
            raise RuntimeFailure("上游生成失败")
        if kind == "response.output_text.delta" and isinstance(frame.get("delta"), str):
            yield RuntimeEvent("delta", frame["delta"])
        elif kind == "response.reasoning_summary_text.delta" and isinstance(
            frame.get("delta"), str
        ):
            yield thinking(frame["delta"])
        elif kind in ("response.output_item.added", "response.output_item.done"):
            item = obj(frame.get("item"))
            if item.get("type") == "function_call":
                key = item.get("id") or frame.get("output_index", item.get("call_id"))
                items.setdefault(key, {}).update(item)
        elif kind in (
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
        ):
            key = frame.get("item_id") or frame.get("output_index")
            item = items.setdefault(key, {})
            if kind.endswith(".done"):
                item["arguments"] = frame.get("arguments")
            else:
                item["arguments"] = (item.get("arguments") or "") + (
                    frame.get("delta") or ""
                )
        elif kind in ("response.completed", "response.incomplete"):
            response = obj(frame.get("response"))
            for event in finish(response, items.values(), kind.endswith("incomplete")):
                yield event
            return
    raise RuntimeFailure("上游流提前结束")
