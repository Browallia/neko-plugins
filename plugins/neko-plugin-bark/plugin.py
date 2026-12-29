"""Bark notification channel for Neko PA."""

import asyncio
from dataclasses import dataclass, field, replace
from datetime import datetime
from urllib.parse import urlsplit

from neko_plugin_sdk import (
    DeliveryResult,
    NotificationMessage,
    PluginBase,
    PluginHttpConnectError,
    PluginHttpError,
    PluginHttpTimeoutError,
    redact,
)

LEVELS = {"info": "passive", "warning": "timeSensitive", "urgent": "timeSensitive"}


def validate_url(url, *, https_remote=False):
    parsed = urlsplit(url)
    port = parsed.port
    if (
        port == 0
        or not parsed.hostname
        or parsed.username is not None
        or any(c.isspace() or c == "\\" for c in url)
        or parsed.scheme not in {"http", "https"}
    ):
        raise ValueError("无效的 URL")
    if https_remote and (
        parsed.query
        or parsed.fragment
        or (
            parsed.scheme == "http"
            and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
        )
    ):
        raise ValueError("Bark 服务器须使用 HTTPS，本机回环除外")


def in_quiet_hours(start, end, now=None):
    current = (now or datetime.now().astimezone()).strftime("%H:%M")
    if start <= end:
        return start <= current < end
    return current >= start or current < end


def event_key(event, data):
    key = data.get("dedup_key")
    if isinstance(key, str) and key.strip():
        return key.strip()
    if event.startswith("subtask."):
        return f"{event}:{data['subtask_id']}:{data.get('attempt', 0)}"
    if event == "decision.required":
        return f"decision:{data['message_id']}"
    if event == "approval.required":
        return f"approval:{data['approval_id']}"
    if event == "echo.due":
        return f"echo:{data['echo_id']}:{data['due_date']}"
    if event == "todo.due":
        return f"todo:{data['task_id']}:{data.get('due_at') or data['day']}"
    if event == "dreaming.report_ready":
        return f"dreaming:{data['day']}"
    raise ValueError("未知通知事件")


@dataclass(frozen=True)
class Receipt(DeliveryResult):
    suppressed_by: str = ""
    status: str = field(init=False)

    def __post_init__(self):
        status = (self.skipped_reason or "sent") if self.ok else "failed"
        object.__setattr__(self, "status", status)


def normalize(result):
    if isinstance(result, Receipt):
        return result
    reason = result.skipped_reason
    source = ""
    if reason in {
        "quiet_hours",
        "gate:quiet_hours",
        "gate:quiet_hours_feed",
        "quiet_hours_suppressed",
    }:
        reason, source = "quiet_hours_suppressed", "host"
    elif reason in {"gate:dedup_24h", "gate:deduplicated"}:
        reason = "deduplicated"
    return Receipt(
        result.ok,
        result.channel_id,
        provider_message_id=result.provider_message_id,
        skipped_reason=reason,
        error=result.error,
        suppressed_by=source,
    )


class BarkPlugin(PluginBase):
    channel_id = "bark_ios"

    def validate_config(self, config):
        validate_url(config["server_url"], https_remote=True)
        if config["neko_web_base_url"]:
            validate_url(config["neko_web_base_url"])

    async def send(self, message):
        cfg = self.ctx.config
        key = self.ctx.secrets.get("device_key")
        if not key:
            return Receipt(False, self.channel_id, error="请先配置 Bark Device Key")
        if (
            cfg["quiet_hours_enabled"]
            and not message.bypass_quiet_hours
            and in_quiet_hours(cfg["quiet_hours_start"], cfg["quiet_hours_end"])
        ):
            return Receipt(
                True,
                self.channel_id,
                skipped_reason="quiet_hours_suppressed",
                suppressed_by="plugin",
            )
        title = redact(message.title)
        body = redact(message.body)
        group = redact(message.group or cfg["default_group"] or "Neko")
        url = redact(message.url or cfg["neko_web_base_url"])
        payload = {
            "device_key": key,
            "title": title[:60],
            "body": body[:500],
            "group": group[:32],
            "level": message.metadata.get("bark_level")
            or LEVELS.get(message.severity, cfg["default_level"]),
        }
        if cfg["sound"]:
            payload["sound"] = cfg["sound"]
        if url:
            try:
                validate_url(url)
            except ValueError:
                return Receipt(False, self.channel_id, error="无效的通知跳转地址")
            payload["url"] = url
        endpoint = cfg["server_url"].rstrip("/") + "/push"
        loopback = urlsplit(endpoint).hostname in {"localhost", "127.0.0.1", "::1"}
        for delay in (0.25, 0.5, None):
            try:
                response = await self.ctx.http.post(
                    endpoint,
                    json=payload,
                    timeout=8,
                    connect_timeout=2,
                    max_response_bytes=65536,
                    allow_loopback=loopback,
                    allow_private=not loopback,
                )
                response.raise_for_status()
                data = response.json()
                if isinstance(data, dict) and data.get("code") == 200:
                    return Receipt(True, self.channel_id)
                return Receipt(
                    False, self.channel_id, error="Bark 拒绝推送，请检查设备配置"
                )
            except PluginHttpConnectError:
                if delay is not None:
                    await asyncio.sleep(delay)
            except PluginHttpTimeoutError:
                return Receipt(False, self.channel_id, error="Bark 请求超时")
            except (PluginHttpError, ValueError):
                return Receipt(
                    False, self.channel_id, error="Bark 请求失败，请检查服务地址"
                )
        return Receipt(False, self.channel_id, error="无法连接到 Bark 服务")

    async def test_connection(self):
        return await self.send(
            NotificationMessage(
                "Neko 测试通知",
                "Bark 已收到 Neko 的测试请求。",
                category="manual",
                bypass_quiet_hours=True,
            )
        )

    async def invoke_tool(self, tool_name, args):
        if tool_name != "send_ios_notification":
            return {"ok": False, "error": "未知 Bark 工具"}
        result = await self.send(
            NotificationMessage(
                args["title"],
                args["body"],
                category="manual",
                bypass_quiet_hours=True,
                group=args.get("group", ""),
                url=args.get("url", ""),
                metadata={"bark_level": args.get("level")},
            )
        )
        return {
            "ok": result.ok,
            "status": result.status,
            "skipped": result.skipped_reason,
            "error": result.error,
        }

    async def on_event(self, event, data):
        cfg = self.ctx.config
        category = event.split(".")[0]
        if event == "decision.required":
            if not cfg["notify_pending_decisions"]:
                return None
            group = "需确认"
            message = NotificationMessage(
                f"[需确认] {data['title']}",
                data["summary"],
                severity="warning",
            )
        elif event not in cfg["subscribed_events"]:
            return None
        elif category == "subtask":
            title = data.get("title", "")
            group = "任务"
            if event == "subtask.completed":
                summary = data.get("summary")
                if (
                    data.get("needs_attention") is True
                    or data.get("closeout_status") == "partial"
                ):
                    group = "需确认"
                    message = NotificationMessage(
                        f"[需确认] {title}",
                        data.get("attention_reason")
                        or summary
                        or "请回到 Neko 确认后续处理。",
                        severity="warning",
                    )
                else:
                    if (data.get("duration_sec") or 0) < cfg[
                        "min_subtask_duration_sec"
                    ]:
                        return None
                    message = NotificationMessage(
                        f"[任务完成] {title}", summary or "请回到 Neko 查看报告。"
                    )
            elif event == "subtask.failed":
                message = NotificationMessage(
                    f"[任务失败] {title}",
                    data.get("error") or "请回到 Neko 查看详情。",
                    severity="warning",
                )
            else:
                message = NotificationMessage(
                    f"[任务卡住] {title}",
                    f"已静默 {data.get('idle_sec', 0)} 秒。",
                    severity="warning",
                )
        elif event == "approval.required":
            group = "审批"
            message = NotificationMessage(
                "[安全审批] 需要你的确认",
                f"{data['tool_name']} 等待确认：{data['summary']}",
                severity="urgent",
                bypass_quiet_hours=True,
            )
        elif event == "echo.due":
            group = "复盘"
            message = NotificationMessage(
                "[复盘] 决策复盘已到期", data["decision_quote"]
            )
        elif event == "todo.due":
            group = "待办"
            message = NotificationMessage("[待办提醒]", data["content"])
        elif event == "dreaming.report_ready":
            group = "手记"
            message = NotificationMessage(
                "[手记] 夜间整理手记已生成", data["summary"], severity="info"
            )
        else:
            return None
        suffix = f" · {group}"
        base = cfg["default_group"] or "Neko"
        result = await self.ctx.deliver_with_dedup(
            self,
            replace(
                message,
                category=category,
                dedup_key=event_key(event, data),
                group=base[: 32 - len(suffix)] + suffix,
            ),
        )
        return normalize(result)
