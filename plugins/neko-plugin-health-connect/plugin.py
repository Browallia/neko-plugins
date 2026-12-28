"""Universal Android Health Connect & Xiaomi Health / Redmi Watch 6 plugin."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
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
)

from . import analytics, views
from .adapters import InputError, parse_payload
from .db import HealthStore
from .sync import pull_webdav, validate_webdav_url
from .xiaomi_import import import_xiaomi_archive


class HealthConnectPlugin(PluginBase):
    """Ingests `neko_simple_v1`, Health Connect JSON, and Xiaomi CSV/ZIP into local SQLite."""

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        data_dir = ctx.data_dir or Path(".")
        self.store = HealthStore(data_dir / "health_connect.sqlite3")
        self._poll_task: asyncio.Task[None] | None = None
        self._last_sync_summary: str = ""

    def _tz(self) -> str:
        return str(self.ctx.config.get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai"

    def validate_config(self, config: dict[str, Any]) -> None:
        mode = str(config.get("sync_mode") or "webdav")
        if mode == "webdav" and (url := str(config.get("webdav_url") or "").strip()):
            validate_webdav_url(url)

    async def on_load(self) -> None:
        await asyncio.to_thread(self.store.initialize)
        interval = int(self.ctx.config.get("pull_interval_minutes") or 0)
        if (
            self.ctx.config.get("sync_mode") == "webdav"
            and interval > 0
            and str(self.ctx.config.get("webdav_url") or "").strip()
            and self.ctx.secrets.get("webdav_password")
        ):
            self._poll_task = asyncio.create_task(self._poll_loop(interval))

    async def on_unload(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None

    async def _poll_loop(self, interval_minutes: int) -> None:
        while True:
            await asyncio.sleep(max(60, interval_minutes * 60))
            with suppress(Exception):
                await self._run_webdav_sync()

    async def _run_webdav_sync(self) -> dict[str, int]:
        cfg = self.ctx.config
        result = await pull_webdav(
            self.ctx.http,
            self.store,
            base_url=str(cfg.get("webdav_url") or ""),
            username=str(cfg.get("webdav_username") or ""),
            password=str(self.ctx.secrets.get("webdav_password") or ""),
            tz_name=self._tz(),
        )
        self._last_sync_summary = (
            f"WebDAV 拉取完成：新增 {result['imported_files']} 个文件"
            f"（{result['days']} 天指标，{result['sleep']} 晚睡眠，{result['workouts']} 次训练）"
        )
        if result["imported_files"] > 0:
            self.ctx.invalidate_digest_cache()
        self.ctx.notify_state_changed()
        return result

    async def handle_webhook(self, request: Any) -> dict[str, Any]:
        """Accept `POST /api/plugins/neko-plugin-health-connect/webhooks/ingest?format=simple`."""
        raw_body = request.body if isinstance(request.body, (bytes, bytearray)) else b""
        if not raw_body:
            return {"ok": False, "status": 400, "error": "请求体为空"}
        digest = hashlib.sha256(raw_body).hexdigest()
        try:
            payload = json.loads(raw_body.decode("utf-8-sig"))
            bundle = parse_payload(payload, tz_name=self._tz())
        except (ValueError, UnicodeError, InputError) as exc:
            return {"ok": False, "status": 422, "error": str(exc)}

        counts = await asyncio.to_thread(
            self.store.upsert_bundle,
            daily=bundle.daily,
            sleep=bundle.sleep,
            workouts=bundle.workouts,
            source="webhook",
            payload_sha256=digest,
        )
        if not counts["duplicate"]:
            self._last_sync_summary = (
                f"Webhook 已接收：{counts['days']} 天指标，{counts['sleep']} 晚睡眠，{counts['workouts']} 次训练"
            )
            self.ctx.invalidate_digest_cache()
            self.ctx.notify_state_changed()
        return {"ok": True, **counts}

    def get_status_panel(self) -> dict[str, Any]:
        stats = self.store.stats()
        has_data = stats["days"] > 0 or stats["sleep_nights"] > 0
        return {
            "phase": "running" if has_data else "ready",
            "summary": (
                f"已收录 {stats['days']} 天健康指标、{stats['sleep_nights']} 晚睡眠分期与 {stats['workouts']} 次训练"
                + (f"（覆盖 {stats['min_day']} 至 {stats['max_day']}）" if stats["min_day"] else "")
                if has_data
                else "数据库已就绪，可通过坚果云 WebDAV、Webhook 或小米隐私中心 CSV/ZIP 导入数据。"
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
                    "status": "ok",
                    "detail": self._last_sync_summary or f"当前模式：{self.ctx.config.get('sync_mode', 'webdav')}",
                },
            ],
        }

    async def invoke_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        tz = self._tz()
        if tool_name == "hc_get_summary":
            return await asyncio.to_thread(
                analytics.summary,
                self.store,
                tz_name=tz,
                start_date=args.get("start_date"),
                end_date=args.get("end_date"),
                days=int(args.get("days") or 7),
            )
        if tool_name == "hc_recovery_analysis":
            return await asyncio.to_thread(
                analytics.recovery,
                self.store,
                tz_name=tz,
                days=int(args.get("days") or 7),
            )
        if tool_name == "hc_list_workouts":
            return await asyncio.to_thread(
                analytics.list_workouts,
                self.store,
                tz_name=tz,
                start_date=args.get("start_date"),
                end_date=args.get("end_date"),
                workout_type=args.get("workout_type"),
                limit=int(args.get("limit") or 30),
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
        except ValueError as exc:
            return ActionResult(ok=False, error=str(exc))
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
            bundle, meta = await asyncio.to_thread(
                import_xiaomi_archive, path, tz_name=self._tz()
            )
            digest = hashlib.sha256(
                f"xiaomi:{path.name}:{path.stat().st_size}:{int(path.stat().st_mtime)}".encode()
            ).hexdigest()
            counts = await asyncio.to_thread(
                self.store.upsert_bundle,
                daily=bundle.daily,
                sleep=bundle.sleep,
                workouts=bundle.workouts,
                source="xiaomi_export",
                payload_sha256=digest,
            )
        except (ValueError, OSError) as exc:
            return ActionResult(ok=False, error=str(exc))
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

    async def collect_digest(self, request: DigestRequest) -> DigestItem:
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
