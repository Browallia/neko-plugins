"""One host admission per notification, with concurrent webhook delivery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Mapping
from datetime import datetime
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from neko_plugin_sdk import (
    ActionResult,
    DeliveryResult,
    NotificationMessage,
    PluginBase,
    PluginContext,
    redact,
    redact_secrets,
)

from .channels import (
    BOT_HOSTS,
    DRIVERS,
    FormattedAlert,
    dispatch_channel,
    validate_bot_url,
    validate_endpoint,
    validate_sendkey,
)

EVENT_TAGS = {
    "subtask.completed": "Subtask|Done",
    "subtask.failed": "Subtask|Failed",
    "subtask.stalled": "Subtask|Stalled",
    "approval.required": "Approval",
    "decision.required": "Decision",
    "todo.due": "Todo",
    "echo.due": "Echo",
    "dreaming.report_ready": "Briefing",
}
CHANNEL_LABELS = {
    "feishu": "飞书 / Lark",
    "wecom": "企业微信",
    "dingtalk": "钉钉",
    "serverchan": "Server酱",
    "pushdeer": "PushDeer",
    "ntfy": "ntfy",
    "gotify": "Gotify",
    "webhook": "通用 Webhook",
}
_MAX_PARTIAL_ENTRIES = 512
_PARTIAL_TTL_SEC = 1800.0
_INVALID_URL = "无效的通知跳转地址，仅支持 http:// 或 https://"
_TEST_MESSAGE = NotificationMessage(
    title="多通道 Webhook 推送测试",
    body="这是一条 Neko 测试通知，请在接收端确认。",
    category="manual",
    bypass_quiet_hours=True,
    metadata={"event_name": "manual.test"},
)


def in_quiet_hours(start: str, end: str, now: datetime | None = None) -> bool:
    current = (now or datetime.now().astimezone()).strftime("%H:%M")
    if start <= end:
        return start <= current < end
    return current >= start or current < end


def build_tag(namespace: str, category: str, event_name: str = "") -> str:
    ns = (namespace or "Neko").strip() or "Neko"
    if event_name in EVENT_TAGS:
        suffix = EVENT_TAGS[event_name]
    else:
        suffix = {
            "subtask": "Subtask",
            "approval": "Approval",
            "decision": "Decision",
            "todo": "Todo",
            "briefing": "Briefing",
        }.get(category, "Notice")
    return f"[{ns}|{suffix}]"


def _digest(identity: Any) -> str:
    canonical = json.dumps(identity, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _retry_key(message: NotificationMessage) -> str:
    # A prepared gate decision identifies an attempt, not the underlying notification.
    if message.dedup_key and not message.dedup_key.startswith("host-gate:"):
        return _digest(message.dedup_key)
    ids = sorted(
        (key, str(value))
        for key, value in message.metadata.items()
        if isinstance(key, str) and (key == "id" or key.endswith("_id"))
    )
    return _digest((message.category, message.group, message.title, message.body, message.url, ids))


class NotifyPlugin(PluginBase):
    channel_id = "webhook_multi_notify"

    def __init__(self, ctx: PluginContext):
        super().__init__(ctx)
        self._last_delivery: dict[str, DeliveryResult] = {}
        self._partial_delivered: OrderedDict[str, tuple[float, set[str]]] = OrderedDict()
        self._in_flight: dict[tuple[int, str], asyncio.Task[DeliveryResult]] = {}
        self._active_tasks: set[asyncio.Task[DeliveryResult]] = set()
        self._generation = 0
        self._closing = False

    def validate_config(self, config: Mapping[str, Any]) -> None:
        extra = config.get("enabled_channels", [])
        if (
            not isinstance(extra, list)
            or config.get("primary_channel", "feishu") not in DRIVERS
            or any(name not in DRIVERS for name in extra)
        ):
            raise ValueError("推送通道无效")
        for service in BOT_HOSTS:
            if url := config.get(f"{service}_webhook_url"):
                validate_bot_url(service, url)
        if key := config.get("serverchan_sendkey"):
            validate_sendkey(key)
        if url := config.get("neko_web_base_url"):
            validate_endpoint(url, allow_fragment=True)
        for field in ("ntfy_server_url", "gotify_server_url", "pushdeer_endpoint", "generic_webhook_url"):
            if url := config.get(field):
                validate_endpoint(url)

    async def on_config_changed(self, old, new) -> None:
        self._generation += 1
        self._partial_delivered.clear()
        self._last_delivery.clear()

    async def on_unload(self) -> None:
        self._closing = True
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
        self._active_tasks.clear()
        self._in_flight.clear()
        self._partial_delivered.clear()
        self._last_delivery.clear()

    def _channels(self) -> list[str]:
        cfg = self.ctx.config
        return list(dict.fromkeys([cfg["primary_channel"], *cfg["enabled_channels"]]))

    def _sanitize_text(self, text: str) -> str:
        extra = tuple(value for value in self.ctx.secrets.values() if value)
        clean = redact_secrets(redact(text, extra))
        return "".join(c if c.isprintable() or c == "\n" else " " for c in clean)

    def _jump_url(self, value: Any) -> str:
        if not isinstance(value, str) or not value:
            return ""
        url = self._sanitize_text(value)
        if url != value or len(url) > 2048 or any(c.isspace() or c == "\\" for c in url):
            return ""
        try:
            parsed = urlsplit(url)
            host = parsed.hostname
            if (
                parsed.scheme not in {"http", "https"}
                or not host
                or parsed.username is not None
                or parsed.password is not None
                or "%" in parsed.netloc
                or parsed.netloc.endswith(":")
                or parsed.port == 0
            ):
                return ""
            if ":" in host:
                if not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", parsed.netloc):
                    return ""
            else:
                domain = host.removesuffix(".").encode("idna").decode("ascii")
                if len(domain) > 253 or not all(
                    re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                    for label in domain.split(".")
                ):
                    return ""
        except ValueError:
            return ""
        return url

    def _safe_metadata(self, metadata: Mapping[str, Any]) -> dict[str, Any]:
        return {
            k: (self._sanitize_text(v)[:200] if isinstance(v, str) else v)
            for k, v in metadata.items()
            if k in {"event_name", "subtask_id", "approval_id", "message_id", "duration_sec"}
            and isinstance(v, (str, int, float, bool))
        }

    def _format_alert(self, message: NotificationMessage) -> FormattedAlert:
        cfg = self.ctx.config
        raw_title = " ".join(self._sanitize_text(message.title).split()) or "Neko 提醒"
        body = self._sanitize_text(message.body).strip()
        safe_meta = self._safe_metadata(message.metadata)
        event_name = str(safe_meta.get("event_name") or "")
        category = self._sanitize_text(str(message.category or "manual"))[:80]
        namespace = self._sanitize_text(str(cfg.get("tag_namespace") or "Neko"))
        tag = build_tag(namespace, category, event_name)
        if cfg.get("structured_tag_prefix", True) and not raw_title.startswith(tag):
            title = f"{tag} {raw_title}"
        else:
            title = raw_title
        return FormattedAlert(
            raw_title=raw_title[:80],
            title=title[:100],
            body=body[:1000],
            tag=tag,
            category=category,
            event_name=event_name,
            severity=self._sanitize_text(message.severity or "normal")[:16],
            url=self._jump_url(message.url or cfg.get("neko_web_base_url")),
            metadata=safe_meta,
        )

    def _prune_partial(self, now: float) -> None:
        while self._partial_delivered:
            oldest, _ = next(iter(self._partial_delivered.values()))
            if now - oldest < _PARTIAL_TTL_SEC and len(self._partial_delivered) <= _MAX_PARTIAL_ENTRIES:
                break
            self._partial_delivered.popitem(last=False)

    async def _dispatch(
        self, message: NotificationMessage, retry_key: str | None, generation: int
    ) -> DeliveryResult:
        if generation != self._generation:
            return DeliveryResult(False, self.channel_id, error="配置已更改，请重新发送")
        channels = self._channels()
        already_sent: set[str] = set()
        if retry_key:
            self._prune_partial(monotonic())
            if cached := self._partial_delivered.get(retry_key):
                already_sent = cached[1]
        pending = [name for name in channels if name not in already_sent]
        alert = self._format_alert(message)
        ctx = self.ctx
        results = await asyncio.gather(
            *(dispatch_channel(name, ctx.http, ctx.config, ctx.secrets, alert) for name in pending),
            return_exceptions=True,
        )
        receipts = {}
        for name, result in zip(pending, results, strict=True):
            ok, error = (False, "推送请求未完成") if isinstance(result, BaseException) else result
            receipts[name] = DeliveryResult(ok, name, error=self._sanitize_text(error)[:200])
        succeeded = already_sent | {name for name, result in receipts.items() if result.ok}
        failures = [
            f"{CHANNEL_LABELS[name]}（{name}）：{result.error or '发送失败'}"
            for name, result in receipts.items()
            if not result.ok
        ]

        # A result from a retired configuration must not suppress a new destination.
        current = generation == self._generation and not self._closing
        if current:
            if retry_key:
                self._partial_delivered.pop(retry_key, None)
                if failures and succeeded:
                    now = monotonic()
                    self._partial_delivered[retry_key] = (now, succeeded)
                    self._prune_partial(now)
            if any(self._last_delivery.get(name) != result for name, result in receipts.items()):
                self._last_delivery.update(receipts)
                ctx.notify_state_changed()

        if not failures:
            return DeliveryResult(True, self.channel_id)
        summary = ("部分通道发送失败：" if succeeded else "发送失败：") + "；".join(failures)
        if succeeded and retry_key and current:
            sent = "、".join(CHANNEL_LABELS[name] for name in channels if name in succeeded)
            summary += f"；缓存有效期内重试不会重复发送到已成功的通道：{sent}"
        return DeliveryResult(False, self.channel_id, error=summary)

    async def _fan_out(self, message: NotificationMessage, *, use_retry_cache: bool) -> DeliveryResult:
        cfg = self.ctx.config
        if (
            cfg["quiet_hours_enabled"]
            and not message.bypass_quiet_hours
            and in_quiet_hours(cfg["quiet_hours_start"], cfg["quiet_hours_end"])
        ):
            return DeliveryResult(True, self.channel_id, skipped_reason="quiet_hours")
        if self._closing:
            return DeliveryResult(False, self.channel_id, error="推送插件已停用")

        retry_key = _retry_key(message) if use_retry_cache else None
        # Concurrent retries share the same attempt; manual requests are always independent.
        token = (self._generation, retry_key) if retry_key else None
        task = self._in_flight.get(token) if token else None
        if task is None:
            task = asyncio.create_task(self._dispatch(message, retry_key, self._generation))
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)
            if token:
                self._in_flight[token] = task
                task.add_done_callback(
                    lambda done: self._in_flight.pop(token, None)
                    if self._in_flight.get(token) is done else None
                )
        return await asyncio.shield(task)

    async def send(self, message: NotificationMessage) -> DeliveryResult:
        return await self._fan_out(message, use_retry_cache=True)

    async def test_connection(self) -> DeliveryResult:
        return await self._fan_out(_TEST_MESSAGE, use_retry_cache=False)

    def get_status_panel(self) -> dict[str, Any]:
        checks = []
        for name in self._channels():
            result = self._last_delivery.get(name)
            status, detail = "pending", "尚无发送记录"
            if result is not None:
                status, detail = ("pass", "服务已接收") if result.ok else ("fail", result.error)
            checks.append({"id": name, "label": CHANNEL_LABELS[name], "status": status, "detail": detail})
        return {"phase": "running", "summary": "各通道最近一次发送结果", "checklist": checks}

    async def invoke_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name != "send_notification":
            return {"ok": False, "skipped": "invalid_tool", "error": "未知推送工具"}
        raw_url = args.get("url", "")
        try:
            url = self._jump_url(raw_url)
        except ValueError:
            url = ""
        if not url and (not isinstance(raw_url, str) or raw_url.strip()):
            return {"ok": False, "skipped": "invalid_input", "error": _INVALID_URL}
        severity = str(args.get("severity") or "normal")
        res = await self._fan_out(
            NotificationMessage(
                title=str(args.get("title") or ""),
                body=str(args.get("body") or ""),
                category=str(args.get("category") or "manual"),
                severity=severity,
                bypass_quiet_hours=(severity == "urgent"),
                url=url,
            ),
            use_retry_cache=False,
        )
        return {"ok": res.ok, "skipped": res.skipped_reason, "error": res.error}

    async def invoke_action(
        self, action_id: str, params: dict[str, Any] | None = None
    ) -> ActionResult:
        if action_id == "test_connection":
            res = await self.test_connection()
            if res.ok:
                return ActionResult(ok=True, message=res.error or "所有已启用通道均已接收测试请求。")
            return ActionResult(ok=False, error=res.error or "测试推送发送失败")
        return ActionResult(ok=False, error="未知操作")

    async def on_event(self, event: str, data: dict[str, Any]) -> DeliveryResult | None:
        cfg = self.ctx.config
        subscribed = set(cfg.get("subscribed_events") or [])
        if event not in subscribed:
            return None

        category = event.partition(".")[0]
        severity = "normal"
        occurrence = None
        if event in ("subtask.completed", "subtask.failed", "subtask.stalled"):
            id_fields = ("subtask_id", "id")
            occurrence = data.get("attempt")
            if event == "subtask.completed":
                duration = float(data.get("duration_sec") or (data.get("duration_ms") or 0) / 1000.0)
                needs_attention = (
                    data.get("needs_attention")
                    or data.get("requires_attention")
                    or data.get("closeout_status") == "partial"
                )
                if duration < cfg.get("min_subtask_duration_sec", 30) and not needs_attention:
                    return None
                title = data.get("title") or "后台子任务已完成"
                body = (
                    data.get("summary") or data.get("result") or data.get("attention_reason")
                    or "任务已完成，点击返回 Neko 查看完整报告。"
                )
                if needs_attention:
                    severity = "warning"
            else:
                title = data.get("title") or (
                    "后台子任务执行失败" if event == "subtask.failed" else "后台子任务已卡住"
                )
                body = data.get("error") or data.get("summary") or "请打开 Neko 检查子任务状态或重试。"
                severity = "warning"
        elif event == "approval.required":
            id_fields = ("approval_id", "id")
            title = data.get("tool_name") or "需要高危安全审批"
            body = data.get("summary") or "有高危操作正在等待你的审批，请尽快确认。"
            severity = "urgent"
        elif event == "decision.required":
            id_fields = ("message_id", "id")
            title = data.get("title") or "主会话等待你的选择"
            body = data.get("summary") or data.get("body") or "有一张交互确认卡等待你选择。"
        elif event == "todo.due":
            id_fields = ("task_id", "todo_id", "id")
            occurrence = data.get("due_at") or data.get("day")
            title = data.get("title") or "待办到期提醒"
            body = data.get("content") or data.get("summary") or data.get("note") or "已到设定提醒时间。"
        elif event == "echo.due":
            id_fields = ("echo_id", "id")
            occurrence = data.get("due_date") or data.get("day")
            category = "todo"
            title = data.get("title") or "复盘提醒"
            body = data.get("decision_quote") or data.get("summary") or data.get("note") or "已到设定复盘时间。"
        elif event == "dreaming.report_ready":
            id_fields = ("day", "date")
            category = "briefing"
            severity = "info"
            title = "Neko 每日整理与晨报已生成"
            body = data.get("summary") or "今天的记忆整理与早报已就绪，点击查看。"
        else:
            return None

        title = " ".join(self._sanitize_text(str(title)).split()) or "Neko 提醒"
        body = self._sanitize_text(str(body)).strip()
        item_id = next((data[k] for k in id_fields if data.get(k) not in (None, "")), None)
        if event == "dreaming.report_ready" and item_id is None:
            item_id = datetime.now().date().isoformat()
        if supplied := str(data.get("dedup_key") or "").strip():
            identity = ("key", supplied)
        else:
            source = ("id", str(item_id)) if item_id is not None else ("content", title, body)
            identity = (*source, "" if occurrence is None else str(occurrence))
        message = NotificationMessage(
            title=title[:120],
            body=body[:500],
            category=category,
            severity=severity,
            bypass_quiet_hours=severity == "urgent",
            url=self._jump_url(data.get("url")),
            dedup_key=f"wh:{_digest((event, identity))[:40]}",
            metadata=self._safe_metadata({"event_name": event, id_fields[0]: item_id}),
        )
        return await self.ctx.deliver_with_dedup(self, message)
