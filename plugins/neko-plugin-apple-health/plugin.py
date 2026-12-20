"""Apple Health ingress, read-only tools and settings actions."""

import asyncio
import hashlib
import json
import random
import re
import secrets
import sqlite3
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from backend.plugins.sdk import ActionResult, PluginBase

from . import analytics
from .adapters import InputError, parse_payload, timezone_of
from .apple_export import import_history
from .db import Store
from .pullers import (
    PullError,
    ReverseBarkPuller,
    SafeOutboundClient,
    WebDAVPuller,
    https_endpoint,
)
from .sync import sync_relay, sync_webdav

LABELS = {
    "reverse_bark": "Reverse-Bark 中继",
    "webdav": "坚果云 WebDAV",
}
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


SOURCES = {
    "reverse_bark": ("reverse_bark",),
    "webdav": ("webdav",),
    "dual_pull": ("reverse_bark", "webdav"),
    "webhook": (),
}

RELAY_TOKEN = re.compile(r"[A-Za-z0-9_-]{24,128}")
WEBDAV_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def validate_webdav_credentials(username, password):
    if WEBDAV_CONTROL.search(username) or WEBDAV_CONTROL.search(password):
        raise InputError("WebDAV 账号和应用专用密码不能包含控制字符")
    if username and not username.strip():
        raise InputError("WebDAV 账号不能只包含空白")
    if ":" in username:
        raise InputError("WebDAV 账号不能包含冒号")


@dataclass
class PullReport:
    imported: int = 0
    duplicates: int = 0
    rejected: int = 0
    position: str = ""
    errors: list[str] = field(default_factory=list)

    def record(self, status):
        if status == "ok":
            self.imported += 1
        elif status == "duplicate":
            self.duplicates += 1
        else:
            self.rejected += 1

    def warn(self, message):
        if message not in self.errors and len(self.errors) < 3:
            self.errors.append(message)


class AppleHealthPlugin(PluginBase):
    def validate_config(self, config):
        timezone_of(config["timezone"])
        valid_origin(config["public_base_url"])
        for name in ("relay_base_url", "webdav_url", "shortcut_install_url"):
            if config.get(name):
                https_endpoint(config[name], origin=name == "relay_base_url")
        if config.get("shortcut_install_url"):
            url = urlsplit(config["shortcut_install_url"])
            if (
                url.hostname not in {"icloud.com", "www.icloud.com"}
                or not re.fullmatch(r"/shortcuts/[a-fA-F0-9]{32}/?", url.path)
                or url.port not in {None, 443}
            ):
                raise InputError("快捷指令共享链接须为 iCloud 的 /shortcuts/ 地址")
        validate_webdav_credentials(
            config.get("webdav_username", ""),
            config.get("webdav_password", self.ctx.secrets.get("webdav_password", "")),
        )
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
        self.pull_lock = asyncio.Lock()
        self.pull_reschedule = asyncio.Event()
        self.pull_task = None
        self.pull_client = SafeOutboundClient()
        self.pull_state = {}
        self.webdav_position = ""
        self.pull_generation = 0
        self.stopping = False
        await asyncio.to_thread(self.store.initialize)
        await self.refresh_today()
        await self.restore_pull_state()
        self.start_pull_task()

    async def stop_pull_task(self):
        if self.pull_task:
            self.pull_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.pull_task
            self.pull_task = None

    async def on_unload(self):
        self.stopping = True
        self.pull_generation += 1
        await self.stop_pull_task()
        self.import_cancel.set()
        if self.import_task:
            await self.import_task

    async def on_config_changed(self, old, new):
        self.pull_generation += 1
        await self.stop_pull_task()
        self.pull_state = {}
        self.webdav_position = ""
        await self.restore_pull_state()
        self.start_pull_task()
        if old["timezone"] != new["timezone"]:
            await self.refresh_today()

    def pull_ready(self):
        config, values = self.ctx.config, self.ctx.secrets
        result = {}
        for source in SOURCES[config["sync_mode"]]:
            if source == "reverse_bark":
                result[source] = bool(
                    config["relay_base_url"]
                    and RELAY_TOKEN.fullmatch(values.get("relay_pull_token", ""))
                )
            else:
                username = config["webdav_username"]
                password = values.get("webdav_password", "")
                try:
                    validate_webdav_credentials(username, password)
                except InputError:
                    result[source] = False
                    continue
                result[source] = bool(
                    config["webdav_url"] and username and len(password) >= 8
                )
        return result

    def make_puller(self, source):
        config, values = self.ctx.config, self.ctx.secrets
        if source == "reverse_bark":
            return ReverseBarkPuller(
                self.pull_client, config["relay_base_url"], values["relay_pull_token"]
            )
        return WebDAVPuller(
            self.pull_client,
            config["webdav_url"],
            config["webdav_username"],
            values["webdav_password"],
        )

    def source_key(self, source, base):
        username = self.ctx.config["webdav_username"] if source == "webdav" else ""
        digest = hashlib.sha256(f"{base}\0{username}".encode()).hexdigest()
        return f"{source}:{digest}"

    async def restore_pull_state(self):
        for source, ready in self.pull_ready().items():
            if ready:
                puller = self.make_puller(source)
                latest = await asyncio.to_thread(
                    self.store.last_remote_success, self.source_key(source, puller.base)
                )
                if latest:
                    self.pull_state[source] = {"last_payload_at": latest}

    def start_pull_task(self):
        if self.ctx.config["pull_interval_minutes"] and any(self.pull_ready().values()):
            self.pull_task = asyncio.create_task(self.pull_loop())

    async def pull_loop(self):
        interval = self.ctx.config["pull_interval_minutes"] * 60
        while True:
            await self.run_pull()
            while True:
                self.pull_reschedule.clear()
                failures = max(
                    (
                        state.get("consecutive_failures", 0)
                        for state in self.pull_state.values()
                    ),
                    default=0,
                )
                backoff = 60 * 2 ** min(failures - 1, 6) if failures else 0
                delay = min(max(interval, 3600), max(interval, backoff))
                delay *= random.uniform(0.9, 1.1)
                next_run = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
                for state in self.pull_state.values():
                    state["next_run_at"] = next_run
                self.ctx.notify_state_changed()
                try:
                    await asyncio.wait_for(self.pull_reschedule.wait(), delay)
                except TimeoutError:
                    break

    async def run_pull(self, *, test=False, manual=False):
        if self.stopping or self.pull_lock.locked():
            return ActionResult(False, error="已有拉取或连接测试正在运行")
        async with self.pull_lock:
            generation = self.pull_generation
            ready = self.pull_ready()
            if not any(ready.values()):
                return ActionResult(False, error="请先保存所选同步源的地址和凭证")
            zone = self.zone
            archive = self.ctx.config["webdav_post_sync_policy"] == "archive"
            errors = []
            imported = rejected = 0
            for source, configured in ready.items():
                if not configured:
                    if test or manual:
                        errors.append(f"{LABELS[source]}配置尚未完成")
                    continue
                state = self.pull_state.setdefault(source, {})
                stamp = datetime.now(UTC).isoformat()
                if generation != self.pull_generation:
                    return ActionResult(False, error="同步配置已更改，请重试")
                report = PullReport()
                try:
                    puller = self.make_puller(source)
                    namespace = self.source_key(source, puller.base)
                    async with asyncio.timeout(12 if manual or test else 120):
                        if test:
                            await puller.test()
                        elif source == "reverse_bark":
                            await sync_relay(
                                puller, self.store, namespace, zone, report
                            )
                        else:
                            await sync_webdav(
                                puller,
                                self.store,
                                namespace,
                                zone,
                                archive,
                                report,
                                self.webdav_position,
                            )
                        if (
                            not test
                            and not report.errors
                            and (
                                report.imported or report.duplicates or report.rejected
                            )
                        ):
                            await asyncio.to_thread(self.store.trim_remote, namespace)
                except PullError as exc:
                    report.warn(str(exc))
                except TimeoutError:
                    report.warn("本轮同步超时，后续拉取将继续处理")
                except sqlite3.Error:
                    report.warn("本地同步状态写入失败，请重试")
                if self.stopping or generation != self.pull_generation:
                    return ActionResult(False, error="同步配置已更改，请重试")
                error = "；".join(report.errors)
                if test:
                    state.update(last_test_at=stamp, last_test_error=error)
                else:
                    if source == "webdav" and report.position:
                        self.webdav_position = report.position
                    state.update(
                        last_attempt_at=stamp,
                        last_error=error,
                        consecutive_failures=(
                            0 if manual else state.get("consecutive_failures", 0)
                        )
                        + 1
                        if error
                        else 0,
                        items_pulled_last_run=report.imported,
                        rejected_last_run=report.rejected,
                    )
                    if not error:
                        state["last_success_at"] = stamp
                    if report.imported or report.duplicates:
                        state["last_payload_at"] = stamp
                if error:
                    errors.append(f"{LABELS[source]}：{error}")
                imported += report.imported
                rejected += report.rejected
            if not test:
                try:
                    await self.refresh_today()
                except sqlite3.Error:
                    errors.append("本地状态读取失败，请重试")
            self.ctx.notify_state_changed()
            message = (
                "拉取连接测试通过"
                if test
                else f"本轮拉取完成，新增 {imported} 批，格式无效 {rejected} 批"
            )
            return ActionResult(not errors, message, "；".join(errors))

    async def test_pull_connection(self):
        return await self.run_pull(test=True)

    async def sync_now(self):
        result = await self.run_pull(manual=True)
        if result.message:
            self.pull_reschedule.set()
        return result

    async def generate_relay_tokens(self):
        push, pull = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        return ActionResult(
            True,
            "请复制并保存这对令牌。手机使用 PUSH_TOKEN，PA 的拉取配置使用 PULL_TOKEN。",
            data={
                "copy_items": [
                    {"label": "PUSH_TOKEN", "value": push},
                    {"label": "PULL_TOKEN", "value": pull},
                ]
            },
        )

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
                data["pullers"] = {
                    source: dict(state) for source, state in self.pull_state.items()
                }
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
            "复制并保存到本插件的同步令牌字段，然后更新手机配置。",
            data={
                "ingest_token": token,
                "copy_items": [{"label": "同步令牌", "value": token}],
            },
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
        mode = self.ctx.config["sync_mode"]
        ready = (
            self.pull_ready()
            if mode != "webhook"
            else {
                "webhook": token_set and bool(self.ctx.config["public_base_url"]),
            }
        )
        configured = all(ready.values())
        stale = self.store.is_stale(latest)
        badge = (
            "待配置同步源"
            if not configured
            else "待首次同步"
            if not latest
            else ("同步超过 48 小时" if stale else "已同步")
        )
        alerts = []
        for source in SOURCES[mode]:
            state = self.pull_state.get(source, {})
            if error := state.get("last_error") or state.get("last_test_error"):
                alerts.append({"tone": "error", "text": f"{LABELS[source]}：{error}"})
            if rejected := state.get("rejected_last_run"):
                alerts.append(
                    {
                        "tone": "warn",
                        "text": f"{LABELS[source]}：发现 {rejected} 批无效健康数据",
                    }
                )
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
                "tone": "warn" if stale or not configured else "ok",
            },
            "summary": " · ".join(
                [*today_parts, f"最近成功同步 {latest}" if latest else "暂无同步记录"]
            ),
            "alerts": alerts,
            "checklist": [
                *(
                    [
                        {
                            "id": "webhook",
                            "label": "Webhook 地址与令牌",
                            "status": "pass" if configured else "warn",
                            "detail": INGEST_PATH,
                        }
                    ]
                    if mode == "webhook"
                    else []
                ),
                *[
                    {
                        "id": source,
                        "label": LABELS[source],
                        "status": "pass" if configured else "warn",
                        "detail": (
                            f"连接 {state.get('last_test_at', '待测试')} · "
                            f"最近拉取 {state.get('last_attempt_at', '待拉取')} · "
                            f"连续失败 {state.get('consecutive_failures', 0)}"
                        ),
                    }
                    for source, configured in ready.items()
                    if source != "webhook"
                    for state in [self.pull_state.get(source, {})]
                ],
            ],
        }
        origin = self.ctx.config["public_base_url"]
        if mode == "webhook" and origin and (hostname := urlsplit(origin).hostname):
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
