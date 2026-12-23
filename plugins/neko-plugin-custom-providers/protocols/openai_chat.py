from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure

from .common import DONE, call, obj, thinking, usage

PATH = "/chat/completions"


def payload(turn, options):
    messages = [dict(m) for m in turn.messages]
    if turn.images:
        user = next(m for m in reversed(messages) if m["role"] == "user")
        user["content"] = [
            {"type": "text", "text": user["content"]},
            *[
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
                for mime, b64 in turn.encoded_images
            ],
        ]
    return {
        "model": turn.model,
        "messages": messages,
        "stream": turn.stream_response,
        **({"stream_options": {"include_usage": True}} if turn.stream_response else {}),
        **({"max_tokens": turn.max_output_tokens} if turn.max_output_tokens else {}),
        **(
            {"tools": turn.tools}
            if turn.tools and options.get("supports_tools", True)
            else {}
        ),
    }


def tokens(u):
    return usage(
        u.get("prompt_tokens"),
        u.get("completion_tokens"),
        obj(u.get("prompt_tokens_details")).get("cached_tokens"),
    )


def complete(data):
    choice = data["choices"][0]
    msg = choice["message"]
    if msg.get("content"):
        yield RuntimeEvent("delta", msg["content"])
    if msg.get("tool_calls"):
        yield RuntimeEvent("tool_calls", msg["tool_calls"])
    if data.get("usage"):
        yield tokens(data["usage"])
    yield RuntimeEvent("done", meta={"finish_reason": choice["finish_reason"]})


async def events(frames):
    calls, reason, has_content = {}, None, False
    async for frame in frames:
        if frame is DONE:
            if calls or has_content:
                reason = reason or ("tool_calls" if calls else "stop")
            break
        frame = obj(frame)
        if frame.get("error"):
            raise RuntimeFailure("上游生成失败")
        if frame.get("usage"):
            yield tokens(frame["usage"])
        for choice in (frame.get("choices") or [])[:1]:
            delta = obj(choice.get("delta"))
            if delta.get("content"):
                has_content = True
                yield RuntimeEvent("delta", delta["content"])
            if delta.get("reasoning_content"):
                yield thinking(delta["reasoning_content"])
            for index, chunk in enumerate(delta.get("tool_calls") or []):
                tc = calls.setdefault(chunk.get("index", index), call("", "", ""))
                tc["id"] += chunk.get("id") or ""
                for key in ("name", "arguments"):
                    tc["function"][key] += obj(chunk.get("function")).get(key) or ""
            reason = choice.get("finish_reason") or reason
    if not reason:
        raise RuntimeFailure("上游流提前结束")
    if calls:
        yield RuntimeEvent("tool_calls", [calls[i] for i in sorted(calls)])
    yield RuntimeEvent("done", meta={"finish_reason": reason})
