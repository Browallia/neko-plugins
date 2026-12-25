"""Neko plugin entry: generic GitLab/GitHub async external collaboration sensor."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from neko_plugin_sdk import (
    ActionResult,
    DigestItem,
    DigestRequest,
    PluginBase,
    redact_secrets,
)

from .forge.sensor import ForgeSensor
from .forge.sources import AiOrgPresence, GitHubSource, GitLabSource
from .forge.store import ForgeStore
from .forge.types import WorkRef

logger = logging.getLogger(__name__)


class _WatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_id: str = Field(min_length=1, max_length=128)
    urls: list[str] = Field(min_length=1, max_length=20)
    establish_baseline: bool = True


class _AckBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_keys: list[str] = Field(min_length=1, max_length=100)


def _human_event_line(ev: dict[str, Any]) -> str:
    """Render a single forge event into a concise, human-readable line without raw event_key noise."""
    payload = ev.get("payload") or {}
    summary = str(ev.get("summary") or "").strip()
    url = str(payload.get("url") or "").strip()
    try:
        ref = WorkRef.parse(str(ev.get("ref_key") or ""))
        short_repo = ref.repo.rsplit("/", 1)[-1]
        tag = f"{short_repo}{'!' if ref.kind == 'mr' else '#'}{ref.iid}"
    except ValueError:
        ref = None
        short_repo = ""
        tag = ""
    kind_label = {
        "comment_added": "新评论",
        "mr_discovered": "新 MR",
        "mr_updated": "新提交",
        "mr_attention": "需关注",
        "mr_merged": "已合入",
        "peer_hold": "对方等待",
        "inbox_item": "新通知",
    }.get(str(ev.get("kind") or ""), "动态")
    clean_summary = summary
    if ref is not None and ref.repo in clean_summary:
        clean_summary = clean_summary.replace(ref.repo, short_repo)
    line = f"- **[{kind_label}]** {clean_summary or tag}"
    if url:
        line += f"（{url}）"
    return line


class ForgeCollabPlugin(PluginBase):
    store: ForgeStore | None = None
    sensor: ForgeSensor | None = None
    _poll_task: asyncio.Task | None = None
    _stop_event: asyncio.Event | None = None
    _card_events: dict[str, list[str]]

    def __init__(self, ctx):
        super().__init__(ctx)
        self._card_events = {}

    def _secret(self, name: str) -> str:
        if self.ctx.secret_vault and self.ctx.secret_vault.has(name):
            return self.ctx.secret_vault.get(name) or ""
        return str(self.ctx.secrets.get(name) or "")

    def _build_sensor(self) -> ForgeSensor:
        assert self.store is not None
        cfg = self.ctx.config
        forge_type = str(cfg.get("forge_type") or "gitlab")
        base_url = str(
            cfg.get("base_url")
            or ("https://api.github.com" if forge_type == "github" else "https://gitlab.com")
        )
        token = self._secret("access_token")
        source = (
            GitHubSource(base_url, token, http=self.ctx.http)
            if forge_type == "github"
            else GitLabSource(base_url, token, http=self.ctx.http)
        )
        presence = None
        if cfg.get("peer_presence_enabled") and str(cfg.get("peer_presence_url") or "").strip():
            try:
                presence = AiOrgPresence(
                    str(cfg.get("peer_presence_url")),
                    self._secret("peer_presence_key"),
                    http=self.ctx.http,
                )
            except ValueError as exc:
                logger.warning("旁路配置无效，已跳过：%s", redact_secrets(str(exc)))
        return ForgeSensor(
            self.store,
            source,
            self_username=str(cfg.get("username") or ""),
            presence=presence,
            max_delivery_attempts=int(cfg.get("max_delivery_attempts") or 2),
            min_wakeup_interval_sec=int(cfg.get("min_wakeup_interval_sec", 300)),
            on_batch=self._deliver_batch,
            on_unassigned=self._publish_unassigned,
            on_exhausted=self._publish_exhausted,
        )

    async def _close_sensor(self) -> None:
        if self.sensor is None:
            return
        old = self.sensor
        self.sensor = None
        await old.source.aclose()
        if old.presence is not None:
            await old.presence.aclose()

    def _next_card_revision(self, item_key: str) -> int:
        assert self.store is not None
        meta_key = f"card_rev:{item_key}"
        current = int(self.store.get_meta(meta_key, "0") or "0") + 1
        self.store.set_meta(meta_key, str(current))
        return current

    def _upsert_decision_card(
        self,
        item_key: str,
        *,
        title: str,
        events: list[dict[str, Any]],
        options: list[dict[str, Any]],
    ) -> None:
        if self.ctx.attention is None or not events:
            return
        keys = [str(e["event_key"]) for e in events]
        if self._card_events.get(item_key) == keys:
            return
        self._card_events[item_key] = keys
        lines = [_human_event_line(e) for e in events[:6]]
        if len(events) > 6:
            lines.append(f"- ……其余 {len(events) - 6} 条")
        body_text = "\n".join(lines)
        rev = self._next_card_revision(item_key)
        self.ctx.attention.upsert(
            item_key,
            level="decision",
            revision=rev,
            title=title,
            summary=f"{title}（{len(events)} 条）",
            facts={"count": len(events)},
            decision={
                "title": title,
                "allow_custom": False,
                "question": body_text,
                "options": options,
            },
        )

    async def _deliver_batch(
        self, target_id: str, events: list[dict[str, Any]], message: str
    ) -> bool:
        """Decoupled delivery via host domain event bus; falls back to host attention if no subscriber."""
        event_keys = [e["event_key"] for e in events]
        payload = {
            "target_id": target_id,
            "event_keys": event_keys,
            "count": len(events),
            "message": message,
        }
        self.ctx.publish_event("forge.batch_ready", payload)
        routed = self.ctx.emit_domain_event("forge_collab.batch_ready", payload)
        if not routed:
            self._upsert_decision_card(
                f"batch:{target_id}",
                title=f"Git 外部动态 · {target_id}",
                events=events,
                options=[
                    {"id": "dismiss", "label": "已知悉并归档", "recommended": True},
                    {"id": "keep", "label": "暂留待处理"},
                ],
            )
        return True

    async def on_delivery_settled(self, event: str, data: dict[str, Any]) -> None:
        """Auto-ack two-phase cursor when a downstream project session finishes its turn."""
        if self.store is None:
            return
        status = str(data.get("status") or "")
        keys = [str(k) for k in (data.get("event_keys") or []) if isinstance(k, str) and k]
        if status == "done" and keys:
            await asyncio.to_thread(self.store.mark_done, keys)
        elif status == "failed" and keys:
            await asyncio.to_thread(self.store.mark_retryable, keys)

    async def on_unwatch_requested(self, event: str, data: dict[str, Any]) -> None:
        if self.store is None:
            return
        target_id = str(data.get("target_id") or "").strip()
        urls = [str(u).strip() for u in (data.get("urls") or []) if isinstance(u, str) and u.strip()]
        default_forge = str(self.ctx.config.get("forge_type") or "gitlab")
        for raw in urls[:20]:
            try:
                ref = WorkRef.parse(raw, default_forge=default_forge)  # type: ignore[arg-type]
            except ValueError:
                continue
            await asyncio.to_thread(
                self.store.remove_watch, ref.key, target_id=target_id or None
            )

    async def on_watch_requested(self, event: str, data: dict[str, Any]) -> None:
        """Bind explicit watch requests or newly self-created Issues mentioned by a project anchor."""
        if self.sensor is None or self.store is None:
            return
        target_id = str(data.get("target_id") or "").strip()
        urls = [str(u).strip() for u in (data.get("urls") or []) if isinstance(u, str) and u.strip()]
        mode = str(data.get("mode") or "explicit")
        if not target_id or not urls:
            return
        default_forge = str(self.ctx.config.get("forge_type") or "gitlab")
        if mode == "explicit":
            for raw in urls[:20]:
                try:
                    ref = WorkRef.parse(raw, default_forge=default_forge)  # type: ignore[arg-type]
                    await self.sensor.bind(target_id, ref, establish_baseline=True)
                except Exception:
                    continue
            return
        # Auto mode: only bind newly created Issues authored by self_username to avoid false positives.
        me = await self.sensor.ensure_identity()
        cutoff = datetime.now(UTC) - timedelta(minutes=30)
        for raw in urls[:10]:
            try:
                ref = WorkRef.parse(raw, default_forge=default_forge)  # type: ignore[arg-type]
            except ValueError:
                continue
            if ref.kind != "issue" or ref.host != self.sensor.source.host:
                continue
            if await asyncio.to_thread(self.store.find_watch, ref.key):
                continue
            try:
                snap = await self.sensor.source.fetch_item(ref)
            except Exception:
                continue
            if me and snap.author and snap.author.lower() != me:
                continue
            if snap.created_at:
                try:
                    created_dt = datetime.fromisoformat(snap.created_at.replace("Z", "+00:00"))
                    if created_dt.tzinfo is None:
                        created_dt = created_dt.replace(tzinfo=UTC)
                    if created_dt < cutoff:
                        continue
                except ValueError:
                    continue
            await self.sensor.bind(target_id, ref, establish_baseline=True)

    async def _publish_unassigned(self, events: list[dict[str, Any]]) -> None:
        self._upsert_decision_card(
            "unassigned:inbox",
            title="未归属 Git 通知",
            events=events,
            options=[
                {"id": "dismiss", "label": "忽略并清空", "recommended": True},
                {"id": "keep", "label": "仅关闭卡片"},
            ],
        )

    async def _publish_exhausted(self, events: list[dict[str, Any]]) -> None:
        self._upsert_decision_card(
            "exhausted:delivery",
            title="项目会话投递未完成",
            events=events,
            options=[
                {"id": "retry", "label": "重新投递一次", "recommended": True},
                {"id": "dismiss", "label": "忽略并归档"},
            ],
        )

    async def resolve_attention_decision(
        self, item_key, *, option_id, resolution_text, mode, expected_revision
    ):
        if self.store is None:
            return {"ok": False}
        keys = self._card_events.pop(item_key, [])
        if option_id == "dismiss" and keys:
            await asyncio.to_thread(self.store.mark_done, keys)
        elif option_id == "retry" and keys:
            await asyncio.to_thread(self.store.reset_for_retry, keys)
            if self.sensor is not None:
                await self.sensor._dispatch_pending()
        return {"ok": True}

    def _restart_poller(self) -> None:
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            self._poll_task = None
        if not self.ctx.config.get("poll_enabled"):
            return
        self._stop_event = asyncio.Event()
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def _poll_loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            base_interval = max(30, int(self.ctx.config.get("poll_interval_sec") or 180))
            if self.sensor is not None:
                await self.sensor.poll_once()
                backoff = min(600, base_interval * (2 ** min(self.sensor.consecutive_errors, 3)))
            else:
                backoff = base_interval
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
            except TimeoutError:
                continue

    async def on_load(self) -> None:
        assert self.ctx.data_dir is not None
        root = self.ctx.data_dir
        if root.parent.is_symlink() or root.is_symlink():
            raise ValueError("数据目录禁止符号链接")
        self.store = await asyncio.to_thread(ForgeStore, root / "forge_collab.sqlite3")
        self.sensor = self._build_sensor()
        self._restart_poller()

    async def on_config_changed(self, old, new) -> None:
        await self._close_sensor()
        if self.store is not None:
            self.sensor = self._build_sensor()
            self._restart_poller()

    async def on_unload(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._poll_task:
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
            self._poll_task = None
        await self._close_sensor()

    def get_api_router(self) -> APIRouter:
        router = APIRouter(prefix="/forge")

        @router.get("/watches")
        async def list_watches(target_id: str | None = None):
            assert self.store is not None
            items = await asyncio.to_thread(self.store.list_watches, target_id=target_id)
            return {"ok": True, "watches": items}

        @router.post("/watches")
        async def watch_items(body: _WatchBody):
            return await self._watch_external(
                body.target_id, body.urls, establish_baseline=body.establish_baseline
            )

        @router.post("/poll")
        async def poll_now():
            if self.sensor is None:
                raise HTTPException(503, "感官器未就绪")
            return await self.sensor.poll_once()

        @router.post("/ack")
        async def ack(body: _AckBody):
            assert self.store is not None
            count = await asyncio.to_thread(self.store.mark_done, body.event_keys)
            return {"ok": True, "acked": count}

        return router

    async def _watch_external(
        self, target_id: str, urls: list[str], *, establish_baseline: bool = True
    ) -> dict[str, Any]:
        assert self.sensor is not None
        default_forge = str(self.ctx.config.get("forge_type") or "gitlab")
        bound = []
        for raw in urls:
            ref = WorkRef.parse(raw, default_forge=default_forge)  # type: ignore[arg-type]
            row = await self.sensor.bind(
                target_id, ref, establish_baseline=establish_baseline
            )
            bound.append(row)
        return {"ok": True, "bound": bound}

    async def invoke_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        assert self.store is not None and self.sensor is not None
        try:
            if name == "watch_external":
                return await self._watch_external(
                    str(args["target_id"]),
                    list(args["urls"]),
                    establish_baseline=bool(args.get("establish_baseline", True)),
                )
            if name == "unwatch_external":
                target_id = str(args["target_id"])
                default_forge = str(self.ctx.config.get("forge_type") or "gitlab")
                removed = 0
                for raw in args["urls"]:
                    ref = WorkRef.parse(raw, default_forge=default_forge)  # type: ignore[arg-type]
                    if await asyncio.to_thread(
                        self.store.remove_watch, ref.key, target_id=target_id
                    ):
                        removed += 1
                return {"ok": True, "removed": removed}
            if name == "list_watches":
                watches = await asyncio.to_thread(
                    self.store.list_watches, target_id=args.get("target_id")
                )
                counts = await asyncio.to_thread(self.store.counts)
                return {"ok": True, "watches": watches, "counts": counts}
            if name == "poll_external":
                result = await self.sensor.poll_once()
                events = await asyncio.to_thread(
                    self.store.pending_events,
                    target_id=args.get("target_id"),
                    max_attempts=self.sensor.max_delivery_attempts,
                )
                return {**result, "pending_events": events}
            if name == "ack_events":
                acked = await asyncio.to_thread(
                    self.store.mark_done, list(args["event_keys"])
                )
                return {"ok": True, "acked": acked}
            return {"ok": False, "error": f"未知工具：{name}"}
        except (ValueError, KeyError, TypeError) as exc:
            return {"ok": False, "error": redact_secrets(str(exc))}

    async def sync_now(self) -> ActionResult:
        if self.sensor is None:
            return ActionResult(False, error="感官器未初始化")
        res = await self.sensor.poll_once()
        if not res["ok"]:
            return ActionResult(False, error=redact_secrets(str(res.get("error", "同步失败"))))
        return ActionResult(
            True,
            f"同步完成：新增 {res['new_events']} 条动态，投递 {len(res['delivered_targets'])} 个项目",
            data=res,
        )

    async def test_connection(self) -> ActionResult:
        if self.sensor is None:
            return ActionResult(False, error="感官器未初始化")
        try:
            user = await self.sensor.source.probe_identity()
        except Exception as exc:
            return ActionResult(False, error=f"连接失败：{type(exc).__name__}")
        if not user:
            return ActionResult(False, error="未能识别当前用户名，请检查只读令牌")
        return ActionResult(True, f"已连接 {self.sensor.source.host}（@{user}）")

    def get_status_panel(self) -> dict[str, Any]:
        counts = self.store.counts() if self.store else {"watches": 0, "pending": 0, "unassigned": 0}
        err = f" · 最近异常：{self.sensor.last_error}" if self.sensor and self.sensor.last_error else ""
        return {
            "summary": (
                f"已跟进 {counts['watches']} 个对象 · 待处理 {counts['pending']} 条"
                f"（未归属 {counts['unassigned']} 条）{redact_secrets(err)}"
            )
        }

    async def collect_digest(self, request: DigestRequest) -> DigestItem | None:
        counts = (
            await asyncio.to_thread(self.store.counts)
            if self.store
            else {"watches": 0, "pending": 0, "unassigned": 0}
        )
        if request.scope not in ("daily", "weekly"):
            return None
        return DigestItem(
            section_id="forge_collab",
            title="外部协作跟进",
            status="ok" if counts["watches"] else "empty",
            summary=(
                f"跟进中 {counts['watches']} 个 Issue/PR，待处理 {counts['pending']} 条动态"
            ),
        )
