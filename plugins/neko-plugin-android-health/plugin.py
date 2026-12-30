"""Android Health Sync: local records, recovery dashboards and digests."""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from neko_plugin_sdk import (
    ActionResult,
    DigestItem,
    DigestRequest,
    PluginBase,
    ViewPayload,
    ViewRenderContext,
    WebhookRequest,
    redact,
    redact_secrets,
)

from . import analytics, views
from .adapters import InputError
from .db import HealthStore
from .sync import BATCH_DEADLINE_SEC, pull_webdav, validate_webdav_url
from .xiaomi_import import import_xiaomi_archive


class AndroidHealthPlugin(PluginBase):
    """Ingests `neko_simple_v1`, Health Connect JSON, and Xiaomi CSV/ZIP into local SQLite."""

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        data_dir = ctx.data_dir or Path(".")
        self.store = HealthStore(data_dir / "android_health.sqlite3")
        self._poll_task: asyncio.Task[None] | None = None
        self._sync_lock = asyncio.Lock()
        self._active_sync_tasks: set[asyncio.Task[Any]] = set()
        self._inflight_writes: set[asyncio.Task[Any]] = set()
        self._last_sync_summary = ""
        self._last_sync_error = ""
        self._last_rejected_count = 0
        self._last_retry_pending_count = 0

    def _sanitize_error(self, text: str) -> str:
        extra = tuple(value for value in self.ctx.secrets.values() if value)
        return redact_secrets(redact(text, extra))[:300]

    async def _run_tracked_write(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
        self._inflight_writes.add(task)
        task.add_done_callback(self._inflight_writes.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            drained = asyncio.gather(task, return_exceptions=True)
            while not drained.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(drained)
            raise

    def _tz(self) -> str:
        return str(self.ctx.config.get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai"

    def validate_config(self, config: dict[str, Any]) -> None:
        mode = str(config.get("sync_mode") or "webdav")
        if mode == "webdav" and (url := str(config.get("webdav_url") or "").strip()):
            validate_webdav_url(url)

    async def _reschedule_polling(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None
        interval = int(self.ctx.config.get("pull_interval_minutes") or 0)
        if (
            self.ctx.config.get("sync_mode") == "webdav"
            and interval > 0
            and str(self.ctx.config.get("webdav_url") or "").strip()
            and str(self.ctx.config.get("webdav_username") or "").strip()
            and self.ctx.secrets.get("webdav_password")
        ):
            self._poll_task = asyncio.create_task(self._poll_loop(interval))

    async def on_load(self) -> None:
        await asyncio.to_thread(self.store.initialize)
        await self._reschedule_polling()

    async def on_config_changed(self, old: dict[str, Any], new: dict[str, Any]) -> None:
        await self._reschedule_polling()

    async def on_unload(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None
        current = asyncio.current_task()
        sync_tasks = [
            task
            for task in self._active_sync_tasks
            if task is not current and not task.done()
        ]
        for task in sync_tasks:
            task.cancel()
        if sync_tasks:
            drained = asyncio.gather(*sync_tasks, return_exceptions=True)
            while not drained.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(drained)
        async with self._sync_lock:
            pass
        writes = [task for task in self._inflight_writes if not task.done()]
        if writes:
            drained = asyncio.gather(*writes, return_exceptions=True)
            while not drained.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(drained)

    async def _poll_loop(self, interval_minutes: int) -> None:
        while True:
            await asyncio.sleep(max(60, interval_minutes * 60))
            try:
                await self._run_webdav_sync()
            except Exception as exc:
                self._record_sync_error(exc)

    def _record_sync_error(self, exc: Exception) -> None:
        raw = (
            str(exc) if isinstance(exc, ValueError) else f"WebDAV 同步异常（{type(exc).__name__}）"
        )
        self._last_sync_error = self._sanitize_error(raw)
        self.ctx.notify_state_changed()

    async def _run_webdav_sync(self) -> dict[str, Any]:
        deadline = time.monotonic() + BATCH_DEADLINE_SEC
        task = asyncio.current_task()
        if task is not None:
            self._active_sync_tasks.add(task)
        try:
            async with self._sync_lock:
                cfg = self.ctx.config
                result = await pull_webdav(
                    self.ctx.http,
                    self.store,
                    base_url=str(cfg.get("webdav_url") or ""),
                    username=str(cfg.get("webdav_username") or ""),
                    password=str(self.ctx.secrets.get("webdav_password") or ""),
                    tz_name=self._tz(),
                    batch_deadline_sec=deadline - time.monotonic(),
                )
                self._last_rejected_count = result["rejected"]
                self._last_retry_pending_count = result["retry_pending"]
                self._last_sync_error = (
                    self._sanitize_error(result["last_error"])
                    if result["last_error"]
                    else ""
                )
                self._last_sync_summary = (
                    f"WebDAV 新增 {result['imported_files']} 个文件，重复 {result['duplicates']} 个，"
                    f"拒绝 {result['rejected']} 个，等待重试 {result['retry_pending']} 个，剩余 {result['remaining']} 个"
                    f"（{result['days']} 天指标，{result['sleep']} 晚睡眠，{result['workouts']} 次训练）"
                )
                if result["imported_files"] > 0:
                    self.ctx.invalidate_digest_cache()
                self.ctx.notify_state_changed()
                return result
        finally:
            if task is not None:
                self._active_sync_tasks.discard(task)

    async def handle_webhook(self, request: WebhookRequest) -> dict[str, Any]:
        try:
            counts = await self._run_tracked_write(
                self.store.ingest_json, request.body_bytes, source="webhook", tz_name=self._tz()
            )
        except InputError as exc:
            return {
                "ok": False,
                "status": "invalid_input",
                "error": self._sanitize_error(str(exc)),
            }

        if not counts["duplicate"]:
            self._last_sync_summary = (
                f"Webhook 已接收：{counts['days']} 天指标，{counts['sleep']} 晚睡眠，{counts['workouts']} 次训练"
            )
            self.ctx.invalidate_digest_cache()
            self.ctx.notify_state_changed()
        return {"ok": True, **counts}

    def get_status_panel(self) -> dict[str, Any]:
        stats = self.store.stats()
        has_data = any(stats[key] for key in ("days", "sleep_nights", "workouts"))
        failures = self.store.webdav_failure_stats()
        self._last_retry_pending_count = failures["retry_pending"]
        retry_status = (
            f"上次拒绝 {self._last_rejected_count} 个文件；等待重试 {self._last_retry_pending_count} 个，"
            f"已到重试时间 {failures['failed'] - self._last_retry_pending_count} 个"
        )
        if self._last_sync_error:
            retry_status += f"。最近错误：{self._last_sync_error}"
        return {
            "phase": "running" if has_data else "ready",
            "summary": (
                f"已收录 {stats['days']} 天健康指标、{stats['sleep_nights']} 晚睡眠分期与 {stats['workouts']} 次训练"
                + (f"（覆盖 {stats['min_day']} 至 {stats['max_day']}）" if stats["min_day"] else "")
                if has_data
                else "本地健康库已就绪。请配置 WebDAV 或 Webhook 同步，或在高级设置中导入历史记录。"
            ),
            "checklist": [
                {
                    "id": "database",
                    "label": "本地健康库",
                    "status": "ok" if has_data else "warn",
                    "detail": f"{stats['days']} 天指标 / {stats['sleep_nights']} 晚睡眠 / {stats['workouts']} 次训练",
                },
                {
                    "id": "sync",
                    "label": "同步通道",
                    "status": "warn" if self._last_sync_error else "ok",
                    "detail": self._last_sync_summary or f"当前模式：{self.ctx.config.get('sync_mode', 'webdav')}",
                },
                {
                    "id": "webdav_retry",
                    "label": "WebDAV 拒绝与重试",
                    "status": "warn" if self._last_sync_error or failures["failed"] else "ok",
                    "detail": retry_status,
                },
            ],
        }

    async def invoke_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        tz = self._tz()
        if tool_name in ("hc_get_summary", "hc_list_workouts"):
            filters = {"start_date": args.get("start_date"), "end_date": args.get("end_date")}
            if tool_name == "hc_get_summary":
                query = analytics.summary
                filters["days"] = int(args.get("days") or 7)
            else:
                query = analytics.list_workouts
                filters["workout_type"] = args.get("workout_type")
                filters["limit"] = int(args.get("limit") or 30)
            try:
                return await asyncio.to_thread(query, self.store, tz_name=tz, **filters)
            except InputError as exc:
                return {"ok": False, "error": str(exc), "skipped": "invalid_input"}
        if tool_name == "hc_recovery_analysis":
            return await asyncio.to_thread(
                analytics.recovery,
                self.store,
                tz_name=tz,
                days=int(args.get("days") or 7),
            )
        if tool_name == "hc_training_trends":
            return await asyncio.to_thread(
                analytics.trends,
                self.store,
                tz_name=tz,
                weeks=int(args.get("weeks") or 4),
            )
        return {"ok": False, "error": f"未知健康工具：{tool_name}"}

    async def generate_ingest_token(self) -> ActionResult:
        token = secrets.token_urlsafe(32)
        return ActionResult(
            ok=True,
            message="已生成新同步口令，请复制到「Webhook 同步口令」字段并保存。",
            data={"ingest_token": token},
        )

    async def sync_now(self) -> ActionResult:
        try:
            res = await self._run_webdav_sync()
        except Exception as exc:
            self._record_sync_error(exc)
            return ActionResult(ok=False, error=self._last_sync_error)
        if not res["imported_files"] and res["rejected"]:
            return ActionResult(ok=False, error=self._last_sync_error, data=res)
        return ActionResult(
            ok=True,
            message=self._last_sync_summary,
            data=res,
        )

    async def import_xiaomi_archive(self, path_override: str = "") -> ActionResult:
        raw_path = str(
            path_override or self.ctx.config.get("xiaomi_import_path") or ""
        ).strip()
        if not raw_path:
            return ActionResult(
                ok=False, error="请先在配置中填写小米运动健康导出 CSV 或 ZIP 的完整路径"
            )
        path = Path(raw_path).expanduser()
        try:
            bundle, meta, digest = await asyncio.to_thread(
                import_xiaomi_archive, path, tz_name=self._tz()
            )
            path_key = hashlib.sha256(os.fsencode(os.path.normcase(os.path.abspath(path)))).hexdigest()
            counts = await self._run_tracked_write(
                self.store.upsert_bundle,
                daily=bundle.daily,
                sleep=bundle.sleep,
                workouts=bundle.workouts,
                point_versions=bundle.point_versions,
                source="xiaomi_export",
                source_key=path_key,
                payload_sha256=digest,
            )
        except (ValueError, OSError) as exc:
            return ActionResult(ok=False, error=self._sanitize_error(str(exc)))
        if not counts["duplicate"]:
            self.ctx.invalidate_digest_cache()
        self._last_sync_summary = (
            f"小米归档导入完成：{counts['days']} 天指标、{counts['sleep']} 晚睡眠、{counts['workouts']} 次训练"
        )
        self.ctx.notify_state_changed()
        return ActionResult(
            ok=True,
            message=self._last_sync_summary,
            data={**counts, **meta},
        )

    async def invoke_action(
        self, action_id: str, params: dict[str, Any] | None = None
    ) -> ActionResult:
        if action_id == "generate_ingest_token":
            return await self.generate_ingest_token()
        if action_id == "sync_now":
            return await self.sync_now()
        if action_id == "import_xiaomi_archive":
            return await self.import_xiaomi_archive(str((params or {}).get("path") or ""))
        return ActionResult(ok=False, error=f"未知操作：{action_id}")

    async def collect_digest(self, request: DigestRequest) -> DigestItem | None:
        return await asyncio.to_thread(
            views.build_digest, self.store, request, tz_name=self._tz()
        )

    async def render_view(
        self, view_id: str, params: dict[str, Any], render_ctx: ViewRenderContext
    ) -> ViewPayload:
        if view_id == "daily_dashboard":
            return await asyncio.to_thread(
                views.render_daily_dashboard,
                self.store,
                params,
                render_ctx,
                tz_name=self._tz(),
            )
        raise ValueError(f"未知视图：{view_id}")
