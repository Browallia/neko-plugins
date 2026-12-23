from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure

from .common import call, thinking, usage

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
        "instructions": "\n\n".join(instructions),
        "input": items,
        "stream": True,
        **({"reasoning": {"effort": turn.effort}} if turn.effort else {}),
        **(
            {"tools": [{"type": "function", **t["function"]} for t in turn.tools]}
            if turn.tools and options.get("supports_tools", True)
            else {}
        ),
    }


async def events(frames):
    calls = []
    async for frame in frames:
        kind = frame["type"]
        if kind == "response.output_text.delta":
            yield RuntimeEvent("delta", frame["delta"])
        elif kind == "response.reasoning_summary_text.delta":
            yield thinking(frame["delta"])
        elif (
            kind == "response.output_item.done"
            and frame["item"]["type"] == "function_call"
        ):
            i = frame["item"]
            calls.append(call(i["call_id"], i["name"], i["arguments"]))
        elif kind in ("response.completed", "response.incomplete"):
            u = frame["response"].get("usage") or {}
            if u:
                yield usage(
                    u.get("input_tokens"),
                    u.get("output_tokens"),
                    u.get("input_tokens_details", {}).get("cached_tokens"),
                )
            if calls:
                yield RuntimeEvent("tool_calls", calls)
            yield RuntimeEvent(
                "done",
                meta={
                    "finish_reason": "length"
                    if kind.endswith("incomplete")
                    else "tool_calls"
                    if calls
                    else "stop"
                },
            )
            return
    raise RuntimeFailure("上游流提前结束")
