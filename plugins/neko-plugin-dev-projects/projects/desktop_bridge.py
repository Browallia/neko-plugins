"""Deliver turns to native Codex threads and live Desktop Squad anchors."""

import asyncio
import json
import math
from pathlib import Path
from urllib.parse import quote

from neko_plugin_sdk import (
    PluginHttpConnectError,
    PluginHttpError,
    PluginHttpResponse,
    RunnerResult,
    redact_secrets,
)

from . import host

_ACTIVE_STATES = frozenset({"running", "active", "inProgress", "waitingOnApproval", "waitingOnUserInput"})
_INTERACTIVE_WAIT_STATES = frozenset({"waitingOnApproval", "waitingOnUserInput"})
_BUSY_WAIT_TIMEOUT_SEC = 6.0
_BUSY_POLL_INTERVAL_SEC = 0.4
_POLL_INTERVAL_SEC = 0.18
_DEFAULT_BRIDGE_TIMEOUT_SEC = 300.0
_MAX_BRIDGE_TIMEOUT_SEC = 900.0
_FAILURE_STATES = frozenset({"failed", "error", "cancelled", "canceled", "interrupted", "aborted"})
_DONE_STATES = frozenset({"idle", "completed", "done"})


def _extract_error_reason(resp: PluginHttpResponse) -> str:
    try:
        payload = resp.json()
    except ValueError:
        return ""
    raw = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(raw, str):
        return ""
    cleaned = " ".join(raw.split()).strip()
    if not cleaned or redact_secrets(cleaned) != cleaned:
        return ""
    return cleaned[:160]


def studio_endpoint(project: dict) -> tuple[str, str] | None:
    source_dir = project.get("_source_dir")
    if not isinstance(source_dir, str) or not source_dir.strip():
        return None
    if project.get("anchor_provider") != "codex" or not project.get("anchor_thread_id"):
        return None
    try:
        root = Path(source_dir).expanduser()
        if root.is_symlink() or not root.is_dir():
            return None
        state_file = root / str(project["id"]) / "state.json"
        studio_file = root / "studio.json"
        if (
            state_file.parent.is_symlink()
            or state_file.is_symlink()
            or not state_file.is_file()
            or studio_file.is_symlink()
            or not studio_file.is_file()
        ):
            return None
        meta = json.loads(studio_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    port = meta.get("port") if isinstance(meta, dict) else None
    token = meta.get("token") if isinstance(meta, dict) else None
    if type(port) is not int or not (1 <= port <= 65535):
        return None
    if not isinstance(token, str) or not token.strip():
        return None
    return f"http://127.0.0.1:{port}", token.strip()


def _map_activity(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    act_id = raw.get("id")
    raw_type = str(raw.get("type") or "tool")
    raw_status = str(raw.get("status") or "done")
    status = (
        "running"
        if raw_status in ("inProgress", "running", "pending", "active")
        else "failed"
        if raw_status in ("failed", "error", "declined")
        or (isinstance(raw.get("exitCode"), int) and raw["exitCode"] != 0)
        else "done"
    )
    if raw_type == "command":
        kind, title, summary = "command", "执行命令", str(raw.get("command") or "")[:160]
    elif raw_type == "reasoning":
        kind, title, summary = "thinking", "思考过程", str(raw.get("text") or "")[:160]
    elif raw_type in ("fileChange", "file_edit"):
        paths = raw.get("paths") if isinstance(raw.get("paths"), list) else []
        kind, title, summary = "file_edit", "修改文件", ", ".join(str(p) for p in paths[:3])[:160]
    else:
        tool = str(raw.get("tool") or raw.get("name") or raw_type)
        kind, title, summary = "mcp", f"调用 {tool}", str(raw.get("server") or "")[:120]
    return {
        "id": str(act_id or f"{kind}-{title}"),
        "kind": kind,
        "name": kind,
        "title": title,
        "summary": summary,
        "status": status,
    }


async def send_thread_turn(thread_id: str, message: str, cwd: str) -> str:
    """A non-Squad thread has no Studio endpoint. Resume only this app-server ID."""
    prompt = redact_secrets(message)
    task = dict(
        title="Forge",
        prompt=prompt,
        _followup_prompt=prompt,
        main=True,
        auxiliary=True,
        task_mode="review",
        workdir=cwd,
        target_provider="codex",
        target_model="default",
        native_session_id=thread_id,
        require_session=True,
    )
    cancel = asyncio.Event()

    async def ignore(_):
        pass

    async def check_session(actual):
        if actual != thread_id:
            cancel.set()
            raise ValueError("原生会话不匹配")

    result = await host.ctx.runtime.run_turn(
        task,
        [{"role": "user", "content": prompt}],
        ignore,
        cancel,
        on_session=check_session,
        on_delta=ignore,
        on_step=ignore,
        control=None,
    )
    actual = result.meta.get("native_session_id") or result.meta.get("thread_id")
    if result.error or not result.text or cancel.is_set() or (actual and actual != thread_id):
        return "failed"
    return "done"


async def send_anchor_turn(
    project: dict,
    row,
    cancel_event: asyncio.Event,
    on_delta,
    on_step,
) -> RunnerResult | None:
    """Deliver a user message directly into the live Codex Desktop anchor session.

    Return None for an unavailable endpoint or denied/missing feed before sending.
    The caller can then resume the local CLI session (`require_session=True`).
    """
    configured = float(host.ctx.runtime.subtask_timeout)
    budget = (
        min(configured, _MAX_BRIDGE_TIMEOUT_SEC)
        if math.isfinite(configured) and configured > 0
        else _DEFAULT_BRIDGE_TIMEOUT_SEC
    )
    if cancel_event.is_set():
        return RunnerResult(text=None, error="已取消发送。")
    turn = asyncio.create_task(_send_anchor_turn(project, row, cancel_event, on_delta, on_step))
    cancelled = asyncio.create_task(cancel_event.wait())
    try:
        # Bound the complete turn, including polling and callbacks, independently
        # of the managed deadline for each HTTP request.
        async with asyncio.timeout(budget):
            await asyncio.wait((turn, cancelled), return_when=asyncio.FIRST_COMPLETED)
            if cancelled.done():
                return RunnerResult(text=None, error="已停止等待桌面主会话，请在桌面窗口核实投递和进展。")
            return turn.result()
    except TimeoutError:
        return RunnerResult(text=None, error="桌面主会话操作超时，请在桌面窗口核实投递和进展。")
    finally:
        for task in (turn, cancelled):
            task.cancel()
        await asyncio.gather(turn, cancelled, return_exceptions=True)


async def _send_anchor_turn(project, row, cancel_event, on_delta, on_step):
    target = await asyncio.to_thread(studio_endpoint, project)
    if target is None:
        return None
    base_url, token = target
    pid = quote(str(project["id"]), safe="")
    feed_url = f"{base_url}/squads/{pid}/anchor-feed"
    send_url = f"{base_url}/squads/{pid}/send-anchor-message"
    user_text = (
        f"> {row['quoted_role']}: {row['quoted_text']}\n\n{row['text']}"
        if row["reply_to"] and row["quoted_text"]
        else row["text"]
    )

    http = host.ctx.http
    options = dict(
        timeout=12,
        connect_timeout=1.5,
        max_response_bytes=4 * 1024 * 1024,
        allow_loopback=True,
    )
    auth_headers = {"Authorization": f"Bearer {token}"}
    try:
        pre = await http.get(feed_url, headers=auth_headers, **options)
    except PluginHttpConnectError:
        return None
    except PluginHttpError as exc:
        return RunnerResult(text=None, error=f"读取桌面主会话状态失败（{type(exc).__name__}）")

    if pre.status_code in (401, 403, 404):
        return None
    if pre.status_code == 410:
        return RunnerResult(text=None, error="桌面主会话已删除，无法继续发送。")
    if not pre.is_success:
        return RunnerResult(text=None, error=f"读取桌面主会话状态失败（HTTP {pre.status_code}）")
    try:
        baseline = pre.json()
        messages = baseline.get("messages") if isinstance(baseline, dict) else None
        if not isinstance(messages, list):
            raise ValueError
    except ValueError:
        return RunnerResult(text=None, error="桌面主会话状态无效。")
    if baseline.get("threadId") != project.get("anchor_thread_id"):
        return RunnerResult(text=None, error="桌面主会话线程不匹配，未发送。")

    loop = asyncio.get_running_loop()
    baseline_status = str(baseline.get("status") or "")
    if baseline_status in _INTERACTIVE_WAIT_STATES:
        return RunnerResult(
            text=None,
            error="桌面主会话正在等待审批或交互确认，请先在桌面原会话处理后再发送。",
        )
    if baseline_status in _ACTIVE_STATES:
        wait_deadline = loop.time() + _BUSY_WAIT_TIMEOUT_SEC
        while baseline_status in _ACTIVE_STATES and loop.time() < wait_deadline:
            if cancel_event.is_set():
                return RunnerResult(text=None, error="已取消发送。")
            await asyncio.sleep(_BUSY_POLL_INTERVAL_SEC)
            try:
                recheck = await http.get(feed_url, headers=auth_headers, **options)
                if not recheck.is_success:
                    break
                candidate = recheck.json()
                cand_msgs = candidate.get("messages") if isinstance(candidate, dict) else None
                if not isinstance(cand_msgs, list):
                    break
            except (PluginHttpError, ValueError):
                break
            if candidate.get("threadId") != project.get("anchor_thread_id"):
                return RunnerResult(text=None, error="桌面主会话线程不匹配，未发送。")
            baseline = candidate
            messages = cand_msgs
            baseline_status = str(baseline.get("status") or "")
            if baseline_status in _INTERACTIVE_WAIT_STATES:
                return RunnerResult(
                    text=None,
                    error="桌面主会话正在等待审批或交互确认，请先在桌面原会话处理后再发送。",
                )
        if baseline_status in _ACTIVE_STATES:
            return RunnerResult(
                text=None,
                error="桌面主会话正在运行中，请稍候空闲再发送。",
            )

    strict_turn_ids = baseline.get("messageTurnIds") is True
    baseline_ids = {
        item["id"] for item in messages
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }

    if cancel_event.is_set():
        return RunnerResult(text=None, error="已取消发送。")
    try:
        resp = await http.post(
            send_url,
            headers={**auth_headers, "X-Neko-Bridge": "desktop-anchor"},
            json={"text": user_text, "requestId": row["request_id"]},
            **options,
        )
    except PluginHttpError as exc:
        return RunnerResult(text=None, error=f"发送结果未知（{type(exc).__name__}），请核实后再操作。")

    if not resp.is_success:
        reason = _extract_error_reason(resp)
        suffix = f"：{reason}" if reason else ""
        if resp.status_code == 409:
            return RunnerResult(
                text=None,
                error=f"桌面主会话暂不可投递（HTTP 409）{suffix}",
            )
        return RunnerResult(
            text=None,
            error=f"桌面主会话投递失败（HTTP {resp.status_code}）{suffix}",
        )

    try:
        receipt = resp.json()
    except ValueError:
        receipt = {}
    receipt_req_id = receipt.get("requestId") if isinstance(receipt, dict) else None
    req_id_ok = (
        receipt_req_id == row["request_id"]
        if (strict_turn_ids or "requestId" in (receipt if isinstance(receipt, dict) else {}))
        else True
    )
    if (not isinstance(receipt, dict) or receipt.get("sent") is not True
        or receipt.get("threadId") != project.get("anchor_thread_id")
        or not req_id_ok
        or not isinstance(receipt.get("turnId"), str) or not receipt["turnId"]):
        return RunnerResult(text=None, error="桌面主会话回执不匹配，投递状态未知，请核实后再操作。")

    feed_has_turn_ids = strict_turn_ids
    streamed = ""
    latest_text = ""
    idle_polls = 0
    saw_running = False
    saw_scoped_message = False
    seen_step_states: dict[str, tuple[str, str]] = {}
    while True:
        await asyncio.sleep(_POLL_INTERVAL_SEC)
        try:
            poll = await http.get(feed_url, headers=auth_headers, **options)
            if not poll.is_success:
                return RunnerResult(text=None, error=f"读取桌面回复失败（HTTP {poll.status_code}）")
            feed = poll.json()
            messages = feed.get("messages") if isinstance(feed, dict) else None
            if not isinstance(messages, list):
                raise ValueError
        except PluginHttpError as exc:
            return RunnerResult(text=None, error=f"读取桌面回复失败（{type(exc).__name__}）")
        except ValueError:
            return RunnerResult(text=None, error="桌面回复格式无效，请在桌面窗口核实进展。")

        messages = [m for m in messages if isinstance(m, dict)]
        if feed.get("threadId") != project.get("anchor_thread_id"):
            return RunnerResult(text=None, error="桌面主会话线程已变化，无法确认回复。")
        status = str(feed.get("status") or "")
        if status in _INTERACTIVE_WAIT_STATES:
            return RunnerResult(text=None, error="消息已发送，请在桌面原会话处理审批或交互确认。")
        if status in _FAILURE_STATES:
            return RunnerResult(text=None, error="桌面主会话异常结束，请在桌面窗口核实进展。")
        if status in _ACTIVE_STATES:
            saw_running = True

        new_msgs = [m for m in messages if m.get("id") not in baseline_ids]
        has_turn_ids = feed.get("messageTurnIds") is True or any(
            isinstance(m.get("turnId"), str) and m.get("turnId") for m in new_msgs
        )
        if has_turn_ids and not feed_has_turn_ids:
            # Discard unscoped evidence once this peer starts reporting IDs.
            feed_has_turn_ids = True
            latest_text = ""
            saw_scoped_message = False
            idle_polls = 0
        scoped_msgs = (
            [m for m in new_msgs if m.get("turnId") == receipt["turnId"]]
            if feed_has_turn_ids
            else new_msgs
        )
        saw_scoped_message |= bool(scoped_msgs)
        assistant_candidates = [m for m in scoped_msgs if m.get("role") == "assistant"]
        if assistant_candidates:
            current = assistant_candidates[-1]
            activities = current.get("activities")
            for raw_act in activities if isinstance(activities, list) else []:
                mapped = _map_activity(raw_act)
                if mapped:
                    sig = (mapped["status"], mapped["summary"])
                    if seen_step_states.get(mapped["id"]) != sig:
                        seen_step_states[mapped["id"]] = sig
                        if on_step is not None:
                            await on_step(mapped)
            candidate_text = str(current.get("text") or "")
            phase = current.get("phase")
            if candidate_text and phase in (None, "final_answer", "final"):
                latest_text = candidate_text
                if candidate_text.startswith(streamed):
                    diff = candidate_text[len(streamed) :]
                    if diff:
                        streamed = candidate_text
                        if on_delta is not None:
                            await on_delta(diff)

        # With turn IDs, require evidence for this receipt before treating
        # idle as completion. Legacy feeds can only use observed activity.
        observed = saw_scoped_message or (not feed_has_turn_ids and saw_running)
        if status in _DONE_STATES and latest_text:
            return RunnerResult(text=latest_text, meta={"thread_id": project["anchor_thread_id"]})
        # A fast turn can finish between polls; give its final answer a
        # short grace period to appear after the feed first reports idle.
        idle_polls = idle_polls + 1 if observed and status in _DONE_STATES else 0
        if idle_polls >= 3:
            return RunnerResult(text=None, error="桌面主会话已结束但未返回文本回复。")


async def fetch_live_status(project: dict) -> dict:
    """Read live turn status for a Codex Desktop anchor session via host-managed ctx.http."""
    tid = str(project.get("anchor_thread_id") or "").strip()
    if project.get("anchor_provider") != "codex" or not tid or host.ctx.http is None:
        return {"status": "idle", "thread_id": tid}
    target = await asyncio.to_thread(studio_endpoint, project)
    if target is None:
        return {"status": "idle", "thread_id": tid}
    base_url, token = target
    pid = quote(str(project["id"]), safe="")
    feed_url = f"{base_url}/squads/{pid}/anchor-feed"
    try:
        resp = await host.ctx.http.get(
            feed_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=2.5,
            connect_timeout=1.0,
            allow_loopback=True,
            follow_redirects=False,
        )
        if resp.status_code >= 400:
            return {"status": "idle", "thread_id": tid}
        feed = resp.json()
    except (PluginHttpError, ValueError):
        return {"status": "idle", "thread_id": tid}
    if not isinstance(feed, dict) or feed.get("threadId") != tid:
        return {"status": "idle", "thread_id": tid}
    status = str(feed.get("status") or "")
    if status not in _ACTIVE_STATES:
        return {"status": "idle", "thread_id": tid}
    messages = [m for m in (feed.get("messages") or []) if isinstance(m, dict)]
    last_assistant = next(
        (m for m in reversed(messages) if m.get("role") == "assistant"), None
    )
    raw_acts = (last_assistant or {}).get("activities") or []
    steps = [
        mapped
        for raw in (raw_acts if isinstance(raw_acts, list) else [])
        if (mapped := _map_activity(raw)) is not None
    ]
    return {
        "status": "running",
        "thread_id": tid,
        "step_count": len(steps),
        "current_step": steps[-1] if steps else None,
        "recent_steps": steps[-8:],
    }
