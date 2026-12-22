"""Direct bridge to a live Codex Desktop Squad anchor session when active locally."""

import asyncio
import json
from pathlib import Path
from urllib.parse import quote

import httpx

from backend.core import config
from backend.runtime.runners import RunnerResult

_ACTIVE_STATES = frozenset({"running", "active", "inProgress", "waitingOnApproval", "waitingOnUserInput"})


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
            state_file.is_symlink()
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


async def send_anchor_turn(
    project: dict,
    row,
    cancel_event: asyncio.Event,
    on_delta,
    on_step,
) -> RunnerResult | None:
    """Deliver a user message directly into the live Codex Desktop anchor session.

    Returns None only when the local Desktop Squad server is unreachable so the caller
    can safely fall back to local CLI session resume (`require_session=True`).
    """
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

    timeout = httpx.Timeout(12.0, connect=1.5)
    auth_headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        try:
            pre = await client.get(feed_url, headers=auth_headers)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return None
        except httpx.HTTPError as exc:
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
        baseline_ids = {
            item["id"] for item in messages
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }

        try:
            resp = await client.post(
                send_url,
                headers={**auth_headers, "X-Neko-Bridge": "desktop-anchor"},
                json={"text": user_text, "requestId": row["request_id"]},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return None
        except httpx.HTTPError as exc:
            return RunnerResult(text=None, error=f"发送至桌面主会话失败（{type(exc).__name__}）")

        if not resp.is_success:
            return RunnerResult(
                text=None, error=f"桌面主会话暂不可投递（HTTP {resp.status_code}）",
            )

        try:
            receipt = resp.json()
        except ValueError:
            receipt = {}
        if not isinstance(receipt, dict) or not receipt.get("sent"):
            return RunnerResult(text=None, error="桌面主会话未返回有效投递回执。")

        streamed = ""
        latest_text = ""
        saw_running = False
        saw_new_user = False
        seen_step_states: dict[str, tuple[str, str]] = {}
        loop = asyncio.get_running_loop()
        configured_timeout = float(config.SUBTASK_TIMEOUT)
        deadline = (
            None
            if configured_timeout <= 0
            else loop.time() + max(60.0, configured_timeout)
        )

        while not cancel_event.is_set() and (deadline is None or loop.time() < deadline):
            await asyncio.sleep(0.45)
            if cancel_event.is_set():
                break
            try:
                poll = await client.get(feed_url, headers=auth_headers)
                if not poll.is_success:
                    return RunnerResult(text=None, error=f"读取桌面回复失败（HTTP {poll.status_code}）")
                feed = poll.json()
            except (httpx.HTTPError, ValueError):
                continue

            messages = [m for m in (feed.get("messages") or []) if isinstance(m, dict)]
            status = str(feed.get("status") or "")
            if status in _ACTIVE_STATES:
                saw_running = True

            # Locate messages appended after our baseline snapshot.
            new_msgs = [m for m in messages if m.get("id") not in baseline_ids]
            if any(m.get("role") == "user" for m in new_msgs):
                saw_new_user = True
            assistant_candidates = [m for m in new_msgs if m.get("role") == "assistant"]
            if assistant_candidates:
                current = assistant_candidates[-1]
                for raw_act in current.get("activities") or []:
                    mapped = _map_activity(raw_act)
                    if mapped:
                        sig = (mapped["status"], mapped["summary"])
                        if seen_step_states.get(mapped["id"]) != sig:
                            seen_step_states[mapped["id"]] = sig
                            await on_step(mapped)
                candidate_text = str(current.get("text") or "")
                phase = current.get("phase")
                if candidate_text:
                    latest_text = candidate_text
                    if phase in (None, "final_answer", "final") and candidate_text.startswith(streamed):
                        diff = candidate_text[len(streamed) :]
                        if diff:
                            streamed = candidate_text
                            await on_delta(diff)

            if (saw_running or saw_new_user or latest_text) and status not in _ACTIVE_STATES:
                if latest_text:
                    return RunnerResult(
                        text=latest_text,
                        meta={"thread_id": str(feed.get("threadId") or project["anchor_thread_id"])},
                    )
                if saw_running:
                    return RunnerResult(text=None, error="桌面主会话已结束但未返回文本回复。")

        if cancel_event.is_set():
            return RunnerResult(text=None, error="已停止等待桌面主会话回复。")
        return RunnerResult(text=None, error="等待桌面主会话回复超时，请在桌面窗口查看进展。")
