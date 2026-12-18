"""Apple Health ingress, read-only tools and settings actions."""

import asyncio
import hashlib
import json
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from backend.plugins.sdk import ActionResult, PluginBase

from . import analytics
from .adapters import InputError, parse_payload, timezone_of
from .apple_export import import_history
from .db import Store

INGEST_PATH = "/api/plugins/neko-plugin-apple-health/webhooks/ingest"
REPORTS = {
    "health_get_summary": analytics.summary,
    "health_list_workouts": analytics.list_workouts,
    "health_training_trends": analytics.trends,
    "health_recovery_analysis": analytics.recovery,
}


def valid_origin(value):
    if not value:
        return
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.username is None
            and parsed.port != 0
            and parsed.path in ("", "/")
            and not parsed.query
            and not parsed.fragment
            and not any(c.isspace() or c in "\\?#" for c in value)
        ):
            return
    except ValueError:
        pass
    raise InputError("Webhook 公网地址须为 HTTPS 源地址")


class AppleHealthPlugin(PluginBase):
    def validate_config(self, config):
        timezone_of(config["timezone"])
        valid_origin(config["public_base_url"])
        path = config["import_path"]
        if path and not Path(path).expanduser().is_absolute():
            raise InputError("历史导入须使用主机绝对路径")

    @property
    def zone(self):
        return ZoneInfo(self.ctx.config["timezone"])

    async def on_load(self):
        self.store = Store(self.ctx.data_dir)
        self.import_task = None
        self.import_cancel = Event()
        self.import_state = {}
        self.today_summary = {}
        self.last_success = None
        self.status_refresh_lock = asyncio.Lock()
        await asyncio.to_thread(self.store.initialize)
        await self.refresh_today()

    async def on_unload(self):
        self.import_cancel.set()
        if self.import_task:
            await self.import_task

    async def on_config_changed(self, old, new):
        if old["timezone"] != new["timezone"]:
            await self.refresh_today()

    async def refresh_today(self):
        def read_status(today):
            result = analytics.summary(self.store, {"days": 1}, today)
            return (
                result["daily"][0] if result["daily"] else {}
            ), self.store.last_success()

        async with self.status_refresh_lock:
            today = datetime.now(self.zone).date()
            self.today_summary, self.last_success = await asyncio.to_thread(
                read_status, today
            )

    def write_payload(self, raw, format_name, zone, cancelled):
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise InputError("无效 JSON") from None
        batch = parse_payload(payload, format_name, zone)
        payload_hash = hashlib.sha256(raw).hexdigest()
        return self.store.ingest(payload_hash, batch, cancelled)

    async def handle_webhook(self, request):
        cancelled = Event()
        try:
            result = await asyncio.to_thread(
                self.write_payload,
                request.body_bytes,
                request.query_params.get("format", "auto"),
                self.zone,
                cancelled,
            )
            if result["ok"]:
                await self.refresh_today()
                self.ctx.notify_state_changed()
            return result
        except InputError as exc:
            return {"ok": False, "error": str(exc), "status": "invalid_input"}
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            return {
                "ok": False,
                "retryable": True,
                "status": "database_busy",
                "error": "健康数据库写入繁忙，请稍后重试",
            }
        finally:
            cancelled.set()

    async def invoke_tool(self, name, args):
        try:
            if name == "health_sync_status":
                data = await asyncio.to_thread(self.store.status)
                data["import"] = dict(self.import_state)
            elif name == "health_manage_goals":
                if args.get("action", "list") != "list":
                    raise InputError("此工具仅支持列出目标")
                data = {
                    "goals": await asyncio.to_thread(
                        self.store.goal, "list", None, None
                    )
                }
            else:
                result = REPORTS.get(name)
                if result is None:
                    raise InputError("未知健康工具")
                data = await asyncio.to_thread(
                    result, self.store, args, datetime.now(self.zone).date()
                )
            return {"ok": True, **data}
        except InputError as exc:
            return {"ok": False, "error": str(exc), "skipped": "invalid_input"}

    async def on_dreaming(self, event, data):
        # Refresh the local status summary without sending health data over any channel.
        await self.refresh_today()

    async def generate_ingest_token(self):
        token = secrets.token_urlsafe(32)
        return ActionResult(
            True,
            f"复制并保存到本插件的同步令牌字段，然后更新手机配置：{token}",
            data={"ingest_token": token},
        )

    async def save_fitness_goal(self):
        config = self.ctx.config
        key, value = config["goal_key"], config["goal_target_value"]
        bounds = {
            "daily_steps": (1, 300000),
            "weekly_running_km": (0.1, 1000),
            "weekly_workouts": (1, 100),
            "daily_sleep_hours": (0.1, 24),
            "target_weight_kg": (20, 300),
        }
        if config["goal_enabled"] and not bounds[key][0] <= value <= bounds[key][1]:
            return ActionResult(False, error="目标值超出范围")
        action = "set" if config["goal_enabled"] else "disable"
        data = await asyncio.to_thread(self.store.goal, action, key, value)
        return ActionResult(True, "目标已更新", data={"goals": data})

    async def import_local_export(self):
        path = self.ctx.config["import_path"]
        if not path:
            return ActionResult(False, error="请先设置主机上的历史导入文件路径")
        if self.import_task and not self.import_task.done():
            return ActionResult(False, error="已有历史导入正在运行")
        self.import_cancel.clear()
        self.import_state = {"status": "running", "records_processed": 0}
        self.import_task = asyncio.create_task(self.run_import(path, self.zone))
        return ActionResult(True, "历史导入已启动，可在状态面板查看进度")

    def record_import_progress(self, count):
        self.import_state["records_processed"] = count
        self.ctx.notify_state_changed()

    async def run_import(self, path, zone):
        loop = asyncio.get_running_loop()

        def progress(count):
            loop.call_soon_threadsafe(self.record_import_progress, count)

        try:
            result = await asyncio.to_thread(
                import_history, self.store, path, zone, self.import_cancel, progress
            )
            self.import_state.update(
                result,
                status=("duplicate" if result["duplicate"] else result["status"]),
            )
            await self.refresh_today()
        except InputError as exc:
            self.import_state.update(status="error", error=str(exc))
        except Exception:
            self.import_state.update(status="error", error="无法读取或导入本地归档")
        finally:
            self.ctx.notify_state_changed()

    async def verify_storage(self):
        if not await asyncio.to_thread(self.store.verify):
            return ActionResult(False, error="数据库完整性检查失败")
        status = await asyncio.to_thread(self.store.status)
        return ActionResult(True, "数据库可读，同步状态已刷新", data=status)

    def get_status_panel(self):
        latest = self.last_success
        token_set = len(self.ctx.secrets.get("ingest_token", "")) >= 24
        stale = self.store.is_stale(latest)
        badge = (
            "待配置令牌"
            if not token_set
            else "待首次同步"
            if not latest
            else ("同步超过 48 小时" if stale else "已同步")
        )
        alerts = []
        if self.import_state:
            alerts.append(
                {
                    "tone": "info",
                    "text": (
                        f"历史导入 {self.import_state['status']}，已扫描 "
                        f"{self.import_state['records_processed']} 条节点"
                    ),
                }
            )
            if error := self.import_state.get("error"):
                alerts.append({"tone": "error", "text": error})
        today = datetime.now(self.zone).date().isoformat()
        overview = self.today_summary if self.today_summary.get("day") == today else {}
        today_parts = []
        if overview.get("steps") is not None:
            today_parts.append(f"今日 {overview['steps']} 步")
        if overview.get("total_sleep_hours") is not None:
            today_parts.append(f"睡眠 {overview['total_sleep_hours']:.2f} 小时")
        panel = {
            "badge": {
                "label": badge,
                "tone": "warn" if stale or not token_set else "ok",
            },
            "summary": " · ".join(
                [*today_parts, f"最近成功同步 {latest}" if latest else "暂无同步记录"]
            ),
            "alerts": alerts,
            "checklist": [
                {
                    "id": "token",
                    "label": "同步令牌",
                    "status": "pass" if token_set else "warn",
                },
                {"id": "storage", "label": "本地数据库", "status": "pass"},
                {
                    "id": "ingress",
                    "label": "Webhook 路径",
                    "status": "pass",
                    "detail": INGEST_PATH,
                },
            ],
        }
        origin = self.ctx.config["public_base_url"]
        if origin and (hostname := urlsplit(origin).hostname):
            if self.ctx.host_info and self.ctx.host_info.token_strength != "strong":
                alerts.append(
                    {"tone": "warn", "text": "对外使用隧道时请配置强宿主访问令牌"}
                )
            ephemeral = hostname.endswith(".trycloudflare.com")
            panel["access_url"] = {
                "label": "HTTPS 同步地址",
                "url": origin.rstrip("/") + INGEST_PATH,
                "show_qr": True,
                "ephemeral": ephemeral,
            }
        return panel
