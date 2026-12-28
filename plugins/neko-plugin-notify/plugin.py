"""Universal Android multi-channel push notification plugin (HyperOS & Tasker ready)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from neko_plugin_sdk import (
    ActionResult,
    DeliveryResult,
    NotificationMessage,
    PluginBase,
    redact,
)

from .channels import DRIVERS, FormattedAlert, dispatch_channel, validate_endpoint

EVENT_TAGS = {
    "subtask.completed": ("Subtask|Done", "subtask", "normal"),
    "subtask.failed": ("Subtask|Failed", "subtask", "warning"),
    "subtask.stalled": ("Subtask|Stalled", "subtask", "warning"),
    "approval.required": ("Approval", "approval", "urgent"),
    "decision.required": ("Decision", "decision", "normal"),
    "todo.due": ("Todo", "todo", "normal"),
    "echo.due": ("Echo", "todo", "normal"),
    "dreaming.report_ready": ("Briefing", "briefing", "info"),
    "tunnel.online": ("Tunnel|Online", "tunnel", "info"),
}


def in_quiet_hours(start: str, end: str, now: datetime | None = None) -> bool:
    current = (now or datetime.now().astimezone()).strftime("%H:%M")
    if start <= end:
        return start <= current < end
    return current >= start or current < end


def build_tag(namespace: str, category: str, event_name: str = "") -> str:
    ns = (namespace or "Neko").strip() or "Neko"
    if event_name in EVENT_TAGS:
        suffix = EVENT_TAGS[event_name][0]
    else:
        suffix = {
            "subtask": "Subtask",
            "approval": "Approval",
            "decision": "Decision",
            "todo": "Todo",
            "briefing": "Briefing",
        }.get(category, "Notice")
    return f"[{ns}|{suffix}]"


class NotifyPlugin(PluginBase):
    channel_id = "android_multi_notify"

    def validate_config(self, config: dict[str, Any]) -> None:
        channels = config.get("enabled_channels") or []
        if not isinstance(channels, list):
            raise ValueError("启用的推送通道格式无效")
        unknown = [c for c in channels if c not in DRIVERS]
        if unknown:
            raise ValueError(f"包含未知推送通道：{', '.join(unknown)}")
        if config.get("neko_web_base_url"):
            validate_endpoint(config["neko_web_base_url"], allow_private_http=True)
        for field in ("ntfy_server_url", "gotify_server_url", "pushdeer_endpoint", "generic_webhook_url"):
            val = str(config.get(field) or "").strip()
            if val:
                validate_endpoint(val, allow_private_http=True)

    def _format_alert(self, message: NotificationMessage) -> FormattedAlert:
        cfg = self.ctx.config
        raw_title = redact(message.title).strip() or "Neko 提醒"
        body = redact(message.body).strip()
        event_name = str(message.metadata.get("event_name") or "")
        category = str(message.category or "manual")
        tag = build_tag(str(cfg.get("tag_namespace") or "Neko"), category, event_name)
        if cfg.get("structured_tag_prefix", True) and not raw_title.startswith("["):
            title = f"{tag} {raw_title}"
        else:
            title = raw_title
        url = redact(message.url or str(cfg.get("neko_web_base_url") or "")).strip()
        safe_meta = {
            k: v
            for k, v in message.metadata.items()
            if k in {"event_name", "subtask_id", "approval_id", "message_id", "duration_sec"}
            and isinstance(v, (str, int, float, bool))
        }
        return FormattedAlert(
            raw_title=raw_title[:80],
            title=title[:100],
            body=body[:1000],
            tag=tag,
            category=category,
            event_name=event_name,
            severity=message.severity or "normal",
            url=url,
            metadata=safe_meta,
        )

    async def send(self, message: NotificationMessage) -> DeliveryResult:
        cfg = self.ctx.config
        channels = [c for c in (cfg.get("enabled_channels") or []) if c in DRIVERS]
        if not channels:
            return DeliveryResult(False, self.channel_id, error="请先启用至少一个推送通道")
        if (
            cfg.get("quiet_hours_enabled", True)
            and not message.bypass_quiet_hours
            and in_quiet_hours(
                str(cfg.get("quiet_hours_start") or "23:00"),
                str(cfg.get("quiet_hours_end") or "08:00"),
            )
        ):
            return DeliveryResult(True, self.channel_id, skipped_reason="quiet_hours")

        alert = self._format_alert(message)
        results = await asyncio.gather(
            *(
                dispatch_channel(ch, self.ctx.http, cfg, dict(self.ctx.secrets), alert)
                for ch in channels
            )
        )
        ok_channels = [ch for ch, (ok, _) in zip(channels, results, strict=True) if ok]
        errors = [
            f"{ch}: {err}"
            for ch, (ok, err) in zip(channels, results, strict=True)
            if not ok and err
        ]
        if ok_channels:
            return DeliveryResult(True, self.channel_id)
        return DeliveryResult(
            False,
            self.channel_id,
            error="；".join(errors) or "全部已启用推送通道发送失败",
        )

    async def test_connection(self) -> DeliveryResult:
        return await self.send(
            NotificationMessage(
                title="手机通道联通测试",
                body="Neko 安卓多通道推送已就绪，可用于 HyperOS 自动化 / Tasker 语音播报与焦点联动。",
                category="manual",
                severity="normal",
                bypass_quiet_hours=True,
                metadata={"event_name": "manual.test"},
            )
        )

    def get_status_panel(self) -> dict[str, Any]:
        channels = [c for c in (self.ctx.config.get("enabled_channels") or []) if c in DRIVERS]
        return {
            "phase": "running" if channels else "stopped",
            "summary": (
                f"已启用 {len(channels)} 个安卓推送通道：{', '.join(channels)}"
                if channels
                else "尚未勾选推送通道，请在设置中启用至少一个通道。"
            ),
            "checklist": [
                {
                    "id": "channels",
                    "label": "推送通道",
                    "status": "ok" if channels else "warn",
                    "detail": ", ".join(channels) if channels else "未配置",
                },
                {
                    "id": "tag_prefix",
                    "label": "HyperOS / Tasker 标签前缀",
                    "status": "ok" if self.ctx.config.get("structured_tag_prefix", True) else "warn",
                    "detail": "已开启 [Neko|...] 前缀"
                    if self.ctx.config.get("structured_tag_prefix", True)
                    else "已关闭",
                },
            ],
        }

    async def invoke_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name != "send_android_notification":
            return {"ok": False, "error": f"未知推送工具：{tool_name}"}
        severity = str(args.get("severity") or "normal")
        res = await self.send(
            NotificationMessage(
                title=str(args.get("title") or ""),
                body=str(args.get("body") or ""),
                category=str(args.get("category") or "manual"),
                severity=severity,
                bypass_quiet_hours=(severity == "urgent"),
                url=str(args.get("url") or ""),
            )
        )
        return {"ok": res.ok, "skipped": res.skipped_reason, "error": res.error}

    async def invoke_action(
        self, action_id: str, params: dict[str, Any] | None = None
    ) -> ActionResult:
        if action_id == "test_connection":
            res = await self.test_connection()
            if res.ok:
                return ActionResult(ok=True, message="测试推送已发送到所有已启用的安卓通道。")
            return ActionResult(ok=False, error=res.error or "测试推送发送失败")
        return ActionResult(ok=False, error=f"未知操作：{action_id}")

    async def on_event(self, event: str, data: dict[str, Any]) -> DeliveryResult | None:
        cfg = self.ctx.config
        subscribed = set(cfg.get("subscribed_events") or [])
        if event not in subscribed:
            return None

        _, category, default_severity = EVENT_TAGS.get(event, ("Notice", "manual", "normal"))
        if event == "subtask.completed":
            min_sec = int(cfg.get("min_subtask_duration_sec", 30))
            duration = float(data.get("duration_sec") or (data.get("duration_ms") or 0) / 1000.0)
            if duration < min_sec and not data.get("requires_attention"):
                return None
            title = str(data.get("title") or "后台子任务已完成")
            body = str(data.get("summary") or data.get("result") or "任务已完成，点击返回 Neko 查看完整报告。")
            key = f"subtask:done:{data.get('subtask_id') or data.get('id')}"
            msg = NotificationMessage(
                title=title,
                body=body[:500],
                category="subtask",
                severity="normal",
                dedup_key=key,
                metadata={"event_name": event, "subtask_id": data.get("subtask_id") or data.get("id")},
            )
        elif event in ("subtask.failed", "subtask.stalled"):
            title = str(data.get("title") or ("后台子任务执行失败" if event == "subtask.failed" else "后台子任务已卡住"))
            body = str(data.get("error") or data.get("summary") or "请打开 Neko 检查子任务状态或重试。")
            key = f"{event}:{data.get('subtask_id') or data.get('id')}"
            msg = NotificationMessage(
                title=title,
                body=body[:500],
                category="subtask",
                severity="warning",
                dedup_key=key,
                metadata={"event_name": event, "subtask_id": data.get("subtask_id") or data.get("id")},
            )
        elif event == "approval.required":
            title = str(data.get("tool_name") or "需要高危安全审批")
            body = str(data.get("summary") or "有高危操作正在等待你的审批拍板，请尽快确认。")
            key = f"approval:{data.get('approval_id') or data.get('id')}"
            msg = NotificationMessage(
                title=title,
                body=body[:500],
                category="approval",
                severity="urgent",
                bypass_quiet_hours=bool(cfg.get("approval_bypass_quiet", True)),
                dedup_key=key,
                metadata={"event_name": event, "approval_id": data.get("approval_id") or data.get("id")},
            )
        elif event == "decision.required":
            title = "主会话等待你的选择"
            body = str(data.get("summary") or data.get("body") or "有一张交互确认卡等待你选择。")
            key = f"decision:{data.get('message_id') or data.get('id')}"
            msg = NotificationMessage(
                title=title,
                body=body[:500],
                category="decision",
                severity="normal",
                dedup_key=key,
                metadata={"event_name": event, "message_id": data.get("message_id")},
            )
        elif event == "tunnel.online":
            public_url = str(data.get("public_url") or "").strip()
            stable_url = str(data.get("stable_url") or "").strip()
            target_url = stable_url or public_url
            if not target_url:
                return None
            ephemeral = bool(data.get("ephemeral"))
            if stable_url and stable_url != public_url:
                mode_label = "固定入口已自动同步（PWA 无需重装）"
                body = f"固定入口：{stable_url}\n状态：{mode_label}"
            else:
                mode_label = "临时地址（重启已更新）" if ephemeral else "固定地址"
                body = f"最新外网地址：{target_url}\n模式：{mode_label}"
            title = "家庭主机 Neko 远程隧道已上线"
            msg = NotificationMessage(
                title=title,
                body=body[:500],
                category="tunnel",
                severity="info",
                bypass_quiet_hours=ephemeral,
                url=target_url,
                dedup_key=f"tunnel:online:{target_url}:{public_url}",
                metadata={"event_name": event, "ephemeral": ephemeral},
            )
        elif event in ("todo.due", "echo.due"):
            title = str(data.get("title") or ("待办到期提醒" if event == "todo.due" else "复盘提醒"))
            body = str(data.get("summary") or data.get("note") or "已到设定提醒时间。")
            key = f"{event}:{data.get('id') or title}"
            msg = NotificationMessage(
                title=title,
                body=body[:500],
                category="todo",
                severity="normal",
                dedup_key=key,
                metadata={"event_name": event},
            )
        elif event == "dreaming.report_ready":
            title = "Neko 每日整理与晨报已生成"
            body = str(data.get("summary") or "今天的记忆整理与早报已就绪，点击查看。")
            key = f"dreaming:{data.get('date') or datetime.now().date().isoformat()}"
            msg = NotificationMessage(
                title=title,
                body=body[:500],
                category="briefing",
                severity="info",
                dedup_key=key,
                metadata={"event_name": event},
            )
        else:
            msg = NotificationMessage(
                title=str(data.get("title") or event),
                body=str(data.get("summary") or data.get("body") or ""),
                category=category,
                severity=default_severity,
                metadata={"event_name": event},
            )

        return await self.ctx.deliver_with_dedup(self, msg)
