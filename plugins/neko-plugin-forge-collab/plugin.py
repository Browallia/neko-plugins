"""Neko plugin entry: generic GitLab/GitHub async external collaboration sensor."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from neko_plugin_sdk import (
    ActionResult,
    DigestItem,
    DigestRequest,
    PluginBase,
    PluginHttpError,
)

from .forge.sensor import DEFAULT_BOTS, ForgeSensor, _tag
from .forge.sources import AiOrgPresence, GitHubSource, GitLabSource, _clean_host
from .forge.store import ForgeStore
from .forge.types import (
    INTENTS,
    ForgeSource,
    Intent,
    SourceKey,
    WorkRef,
    parse_url,
    safe_text,
)

logger = logging.getLogger(__name__)


class _WatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_id: str = Field(min_length=1, max_length=128)
    urls: list[str] = Field(min_length=1, max_length=20)
    intent: Intent | None = None
    establish_baseline: bool = True


class _AckBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_keys: list[str] = Field(min_length=1, max_length=100)


def _change_text(event):
    payload = event.get("payload") or {}
    summary = safe_text(event["summary"])
    if payload.get("review_state"):
        # Partial retries are reconstructed from changes alone by the recipient.
        link = safe_text(payload.get("url") or "")
        if len(link) <= 160:
            summary = f"{link} {summary}".strip()
        summary += " " + (payload.get("review_excerpt") or "")
    return summary.strip()[:300]


def _human_event_line(ev: dict[str, Any]) -> str:
    """Render a single forge event into a concise, human-readable line without raw event_key noise."""
    payload = ev.get("payload") or {}
    summary = str(ev.get("summary") or "").strip()
    url = str(payload.get("url") or "").strip()
    try:
        ref = WorkRef.parse(str(ev.get("ref_key") or ""))
        short_repo = ref.repo.rsplit("/", 1)[-1]
        tag = _tag(ref)
    except ValueError:
        ref = None
        short_repo = ""
        tag = ""
    kind_label = {
        "comment_added": "新评论",
        "mr_discovered": "新 PR/MR",
        "mr_updated": "合并请求更新",
        "mr_attention": "需关注",
        "mr_merged": "已合入",
        "item_closed": "已关闭",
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
        self._follow_lock = asyncio.Lock()
        self._card_events = {}
        self.sources: dict[SourceKey, ForgeSource] = {}
        self._last_watch_digests: dict[str, str] = {}

    def validate_config(self, config):
        for name in ("gitlab_base_url", "github_base_url", "peer_presence_url"):
            if url := str(config.get(name) or "").strip():
                _clean_host(url, require_https=True)

    def _invalidate_digest(self) -> None:
        invalidate = getattr(self.ctx, "invalidate_digest_cache", None)
        if callable(invalidate):
            invalidate()

    def _card_meta_key(self, item_key: str) -> str:
        return f"card_events:{item_key}"

    def _load_card_events(self, item_key: str) -> list[str]:
        if item_key in self._card_events:
            return list(self._card_events[item_key])
        if self.store is None:
            return []
        raw = self.store.get_meta(self._card_meta_key(item_key), "")
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        return [str(k) for k in parsed if isinstance(k, str) and k] if isinstance(parsed, list) else []

    def _save_card_events(self, item_key: str, keys: list[str]) -> None:
        self._card_events[item_key] = list(keys)
        if self.store is not None:
            self.store.set_meta(self._card_meta_key(item_key), json.dumps(keys))

    def _pop_card_events(self, item_key: str) -> list[str]:
        keys = self._load_card_events(item_key)
        self._card_events.pop(item_key, None)
        if self.store is not None:
            self.store.set_meta(self._card_meta_key(item_key), "[]")
        return keys

    def _poll_delay(self, errors=0):
        seconds = max(30, int(self.ctx.config.get("poll_interval_sec") or 180))
        return min(3600, seconds * (2 ** min(errors, 3)))

    def _monitoring(self):
        if self.ctx.config.get("poll_enabled"):
            return {"automatic": True, "interval": self._poll_delay()}
        return {"automatic": False, "notice": "后台检查已关闭。请手动检查动态，或在 Git 协作设置中开启后台检查。"}

    def _platform_problem(self):
        enabled = {"github": "GitHub", "gitlab": "GitLab"}
        missing = [label for k, label in enabled.items() if self.ctx.config.get(k + "_enabled")
                   and not any(kind == k for kind, _ in self.sensor.sources)]
        if missing:
            return "、".join(missing) + " 配置无效，请检查地址和访问令牌。"
        return "" if self.sensor.sources else "请先连接 GitHub 或 GitLab。"

    async def _publish_watch_summaries(self, target_ids: set[str] | None = None, *, removed=None, receipt=None) -> None:
        if self.store is None or self.sensor is None:
            return
        rows = await asyncio.to_thread(self.store.list_watches)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for w in rows:
            tid = str(w.get("target_id") or "").strip()
            if not tid:
                continue
            if target_ids is not None and tid not in target_ids and tid.removeprefix("project:") not in target_ids:
                continue
            pid = tid.removeprefix("project:")
            if ":" in pid:
                continue
            grouped.setdefault(pid, []).append(
                {
                    "ref_key": w["ref_key"],
                    "forge": w["forge"],
                    "host": w["host"],
                    "repo": w["repo"],
                    "kind": w["kind"],
                    "iid": w["iid"],
                    "title": (w.get("title") or "")[:120],
                    "enabled": (w["forge"], w["host"]) in self.sensor.sources,
                    "checked_at": self.sensor.checked_at.get(w["ref_key"]),
                    "check_failed": w["ref_key"] in self.sensor.failed_refs,
                    "intent": w.get("intent") or "",
                    "mode": w.get("follow_mode") or "continuous",
                    "last_state": w.get("last_state") or "",
                    "last_ci_status": w.get("last_ci_status") or "",
                    "last_unmergeable": int(w.get("last_unmergeable") or 0),
                    "parent_ref_key": w.get("parent_ref_key") or "",
                    "updated_at": w.get("updated_at") or "",
                }
            )
        if target_ids is not None:
            for raw in target_ids:
                pid = raw.removeprefix("project:")
                if pid and ":" not in pid:
                    grouped.setdefault(pid, [])
        for pid, items in grouped.items():
            # Leave room for explicit removals in the host's 64 KiB event envelope.
            bounded = []
            remaining = 60 * 1024 - len(json.dumps([removed, receipt], ensure_ascii=False).encode())
            for item in items[:50]:
                remaining -= len(json.dumps(item, ensure_ascii=False).encode()) + 1
                if remaining < 0:
                    break
                bounded.append(item)
            snapshot = {"project_id": pid, "watches": bounded, "total": len(items), **self._monitoring()}
            digest = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
            if not receipt and not removed and self._last_watch_digests.get(pid) == digest:
                continue
            try:
                # This projection is a terminal acknowledgement. It never requests
                # another watch, so it can return to the requesting project.
                sent = self.ctx.emit_domain_event(
                    "forge_collab.watches_updated",
                    {**snapshot, **(receipt or {}), **({"removed": removed} if removed else {})},
                )
                if sent:
                    self._last_watch_digests[pid] = digest
            except Exception as exc:
                logger.warning("同步外部跟进摘要失败：%s", safe_text(str(exc))[:140])

    def _secret(self, name: str) -> str:
        if self.ctx.secret_vault and self.ctx.secret_vault.has(name):
            return self.ctx.secret_vault.get(name) or ""
        return str(self.ctx.secrets.get(name) or "")

    def _build_sensor(self) -> ForgeSensor:
        assert self.store is not None
        cfg = self.ctx.config
        defaults = {"gitlab": "https://gitlab.com", "github": "https://api.github.com"}
        enabled = [kind for kind in defaults if cfg.get(f"{kind}_enabled")]
        self.sources = {}
        usernames = {}
        for kind in enabled:
            prefix = f"{kind}_"
            base_url = str(cfg.get(prefix + "base_url") or defaults[kind])
            token = self._secret(prefix + "access_token")
            try:
                is_custom_gh = kind == "github" and base_url.rstrip("/") != defaults["github"]
                source = (
                    GitHubSource(base_url, token, http=self.ctx.http, allow_private=is_custom_gh)
                    if kind == "github"
                    else GitLabSource(base_url, token, http=self.ctx.http)
                )
            except ValueError as exc:
                logger.warning("平台配置无效：%s", safe_text(f"{kind}: {exc}"))
                continue
            key = (source.forge, source.host)
            self.sources[key] = source
            usernames[key] = str(cfg.get(prefix + "username") or "")
        presence = None
        if cfg.get("peer_presence_enabled") and str(cfg.get("peer_presence_url") or "").strip():
            try:
                presence = AiOrgPresence(
                    str(cfg.get("peer_presence_url")),
                    self._secret("peer_presence_key"),
                    http=self.ctx.http,
                )
            except ValueError as exc:
                logger.warning("任务看板配置无效，已跳过：%s", safe_text(str(exc)))
        return ForgeSensor(
            self.store,
            sources=self.sources,
            usernames=usernames,
            ignored_bots=cfg.get("ignored_bots", DEFAULT_BOTS),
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
        await asyncio.gather(*(src.aclose() for src in old.sources.values()))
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
        if self._load_card_events(item_key) == keys:
            return
        self._save_card_events(item_key, keys)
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

    async def _deliver_batch(self, target_id: str, events: list[dict[str, Any]], message: str) -> bool:
        """Decoupled delivery via host domain event bus; falls back to host attention if no subscriber."""
        event_keys = [e["event_key"] for e in events]
        if target_id.startswith(("personal:", "notify:")):
            watch = await asyncio.to_thread(self.store.find_watch, events[0]["ref_key"])
            if not watch or watch["target_id"] != target_id:
                return False
            merge_only = watch["intent"] == "dependency"
            matched = [e for e in events if not merge_only or e["kind"] == "mr_merged"]
            if matched:
                ref = WorkRef.parse(watch["ref_key"])
                link = f"[{_tag(ref)}]({ref.web_url})"
                prefix = link if len(link) <= 300 else _tag(ref)
                summary = (prefix + " · " + " / ".join(safe_text(e["summary"]) for e in matched))[:500]
                event_id = hashlib.sha256(matched[0]["event_key"].encode()).hexdigest()
                if target_id.startswith("personal:"):
                    result = await asyncio.to_thread(self.ctx.continuations.signal, target_id.split(":")[1],
                        event_id=event_id, summary=summary)
                    if result == "retry":
                        return False
                else:
                    if not self.ctx.attention or self.ctx.attention.closed:
                        return False
                    await asyncio.to_thread(self.ctx.attention.upsert, f"{target_id}:{event_id[:24]}", level="followup", revision=1,
                                              title="合并请求已合入" if merge_only else "Git 有新动态", summary=summary)
                if watch["follow_mode"] == "once":
                    await asyncio.to_thread(self.store.remove_watch, watch["ref_key"], target_id=target_id)
                else:
                    await asyncio.to_thread(self.store.mark_done, event_keys, target_id=target_id)
            else:
                await asyncio.to_thread(self.store.mark_done, event_keys, target_id=target_id)
            return True
        attempt = max((int(e.get("attempts") or 0) for e in events), default=0) + 1
        payload = {
            "target_id": target_id,
            "event_keys": event_keys,
            "attempt": attempt,
            "count": len(events),
            "message": message,
        }
        if not target_id.startswith("thread:"):
            # Keep summaries aligned with keys so a receiver can discard a
            # partial replay without feeding old actions to the project again.
            payload["changes"] = [
                {"ref": e["ref_key"], "kind": e["kind"], "text": _change_text(e)}
                for e in events
            ]
        routed = self.ctx.emit_domain_event("forge_collab.batch_ready", payload)
        if not routed:
            short_target = target_id.removeprefix("project:").removeprefix("thread:")[:12]
            await asyncio.to_thread(
            self._upsert_decision_card,
                f"batch:{target_id}",
                title=f"Git 新动态（会话 {short_target}）",
                events=events,
                options=[
                    {"id": "dismiss", "label": "已知悉并归档", "recommended": True},
                    {"id": "keep", "label": "暂留待处理"},
                ],
            )
        return True

    async def on_delivery_settled(self, event: str, data: dict[str, Any]) -> None:
        """Project storage acknowledges receipt. Desktop threads acknowledge completion."""
        if self.store is None:
            return
        status = str(data.get("status") or "")
        keys = [str(k) for k in (data.get("event_keys") or []) if isinstance(k, str) and k]
        target_id = str(data.get("target_id") or "").strip()
        if not target_id:
            return
        if status == "archived":
            await asyncio.to_thread(self.store.archive_target, target_id)
            self._invalidate_digest()
        elif status in ("accepted", "done") and keys:
            if await asyncio.to_thread(self.store.mark_done, keys, target_id=target_id, accepted=True):
                self._invalidate_digest()
                await self._publish_watch_summaries({target_id})
        elif status == "failed" and keys:
            await asyncio.to_thread(self.store.mark_retryable, keys)

    async def on_branch_watch_requested(self, event: str, data: dict[str, Any]) -> None:
        if not self.store:
            return
        fields = ("target_id", "forge", "host", "repo", "branch")
        if not all(isinstance(data.get(k), str) and data[k].strip() for k in fields):
            return
        try:
            if await asyncio.to_thread(
                self.store.upsert_branch_watch,
                data["target_id"].strip(),
                data["forge"],
                data["host"].lower(),
                data["repo"].strip("/"),
                data["branch"],
                data.get("intent") or "own_pr",
            ):
                self._invalidate_digest()
        except ValueError as exc:
            logger.warning("无效分支上报：%s", safe_text(str(exc)))

    def _parse_ref(self, raw: str) -> WorkRef:
        if raw.strip().startswith(("github:", "gitlab:")):
            return WorkRef.parse(raw)
        host, _ = parse_url(raw.strip())
        default = "github" if ("github", host) in self.sources else "gitlab"
        return WorkRef.parse(raw, default_forge=default)

    async def on_unwatch_requested(self, event: str, data: dict[str, Any]) -> None:
        if self.store is None:
            return
        target_id = str(data.get("target_id") or "").strip()
        if target_id.startswith("project:") and target_id[8:] and data.get("request_id"):
            return await self._project_follow(data, "remove")
        urls = [str(u).strip() for u in (data.get("urls") or []) if isinstance(u, str) and u.strip()]
        if not target_id or target_id.startswith(("watch:", "personal:", "notify:")):
            return
        removed = []
        for raw in urls[:20]:
            try:
                ref = self._parse_ref(raw)
            except ValueError:
                continue
            if await asyncio.to_thread(self.store.remove_watch, ref.key, target_id=target_id or None):
                removed.append(ref.key)
        if removed:
            self._invalidate_digest()
            await self._publish_watch_summaries({target_id}, removed=removed)

    async def on_watch_requested(self, event: str, data: dict[str, Any]) -> None:
        """Bind explicit watch requests or newly self-created Issues mentioned by a project anchor."""
        if self.sensor is None or self.store is None:
            return
        target_id = str(data.get("target_id") or "").strip()
        if target_id.startswith("project:") and target_id[8:] and data.get("request_id"):
            return await self._project_follow(data, "add")
        urls = [str(u).strip() for u in (data.get("urls") or []) if isinstance(u, str) and u.strip()]
        mode = str(data.get("mode") or "explicit")
        intent = data.get("intent") or None
        if not target_id or target_id.startswith(("personal:", "notify:", "watch:")) or not urls or (intent and intent not in INTENTS):
            return
        if mode == "explicit":
            bound_any = False
            for raw in urls[:20]:
                try:
                    await self.sensor.bind(target_id, self._parse_ref(raw), intent=intent)
                    bound_any = True
                except Exception as exc:
                    logger.warning("绑定外部跟进失败：%s", safe_text(str(exc))[:180])
                    continue
            if bound_any:
                self._invalidate_digest()
                await self._publish_watch_summaries({target_id})
            return
        # Auto mode: only bind newly created Issues authored by self_username to avoid false positives.
        cutoff = datetime.now(UTC) - timedelta(minutes=30)
        for raw in urls[:10]:
            try:
                ref = self._parse_ref(raw)
                source = self.sensor.source_for(ref)
            except ValueError:
                continue
            if ref.kind != "issue":
                continue
            if await asyncio.to_thread(self.store.find_watch, ref.key, include_ignored=True):
                continue
            try:
                me = await self.sensor.ensure_identity(source)
                snap = await source.fetch_item(ref)
            except Exception:
                continue
            if not me or snap.author.lower() != me:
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
            try:
                await self.sensor.bind(target_id, ref, intent=intent)
            except (ValueError, PluginHttpError, TimeoutError, OSError) as exc:
                logger.warning("未能自动关注 %s，已跳过：%s", _tag(ref), safe_text(str(exc))[:120])
                continue
            self._invalidate_digest()
            await self._publish_watch_summaries({target_id})

    async def _publish_unassigned(self, events: list[dict[str, Any]]) -> None:
        await asyncio.to_thread(
            self._upsert_decision_card,
            "unassigned:inbox",
            title="未关联会话的 Git 通知",
            events=events,
            options=[
                {"id": "dismiss", "label": "忽略并清空", "recommended": True},
                {"id": "keep", "label": "仅关闭卡片"},
            ],
        )

    async def _publish_exhausted(self, events: list[dict[str, Any]]) -> None:
        await asyncio.to_thread(
            self._upsert_decision_card,
            "exhausted:delivery",
            title="会话通知未能送达",
            events=events,
            options=[
                {"id": "retry", "label": "再试一次", "recommended": True},
                {"id": "dismiss", "label": "忽略并归档"},
            ],
        )

    async def resolve_attention_decision(
        self, item_key, *, option_id, resolution_text, mode, expected_revision
    ):
        if self.store is None:
            return {"ok": False}
        keys = await asyncio.to_thread(self._pop_card_events, item_key)
        if option_id == "dismiss" and keys:
            await asyncio.to_thread(self.store.mark_done, keys)
            self._invalidate_digest()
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
        failures = 0
        while not self._stop_event.is_set():
            try:
                if self.sensor is not None:
                    res = await self.sensor.poll_once()
                    if res.get("new_events"):
                        self._invalidate_digest()
                    await self._publish_watch_summaries()
                backoff = self._poll_delay(self.sensor.consecutive_errors if self.sensor else 0)
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures += 1
                backoff = self._poll_delay(failures)
                logger.warning("Git 后台检查异常（%s），%s 秒后重试", type(exc).__name__, backoff)
            # macOS suspends the event loop's monotonic clock during sleep.
            # Recheck the wall clock after wake without polling the API more often.
            deadline = time.time() + backoff
            while not self._stop_event.is_set() and (remaining := deadline - time.time()) > 0:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=min(remaining, 15))
                except TimeoutError:
                    continue

    async def on_load(self) -> None:
        assert self.ctx.data_dir is not None
        root = self.ctx.data_dir
        if root.parent.is_symlink() or root.is_symlink():
            raise ValueError("数据目录禁止符号链接")
        self.store = await asyncio.to_thread(ForgeStore, root / "forge_collab.sqlite3")
        self.sensor = self._build_sensor()
        await self._publish_watch_summaries()
        self._restart_poller()

    async def on_config_changed(self, old, new) -> None:
        await self._close_sensor()
        if self.store is not None:
            self.sensor = self._build_sensor()
            await self._publish_watch_summaries()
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
            try:
                return await self._watch_external(**body.model_dump())
            except (ValueError, PluginHttpError) as exc:
                raise HTTPException(400, safe_text(str(exc))) from None

        @router.post("/poll")
        async def poll_now():
            if self.sensor is None:
                raise HTTPException(503, "同步服务未就绪")
            res = await self.sensor.poll_once()
            if res.get("new_events"):
                self._invalidate_digest()
            await self._publish_watch_summaries()
            return res

        @router.post("/ack")
        async def ack(body: _AckBody):
            assert self.store is not None
            count = await asyncio.to_thread(self.store.mark_done, body.event_keys)
            if count:
                self._invalidate_digest()
            return {"ok": True, "acked": count}

        return router

    async def _watch_external(
        self,
        target_id: str,
        urls: list[str],
        *,
        establish_baseline: bool = True,
        intent: Intent | None = None,
    ) -> dict[str, Any]:
        assert self.sensor is not None
        if target_id.startswith(("watch:", "personal:", "notify:")):
            raise ValueError("请指定已有项目或桌面会话")
        bound = []
        for raw in urls:
            ref = self._parse_ref(raw)
            row = await self.sensor.bind(
                target_id, ref, establish_baseline=establish_baseline, intent=intent
            )
            bound.append(row)
        if bound:
            self._invalidate_digest()
            await self._publish_watch_summaries({target_id})
        return {"ok": True, "bound": bound, **self._monitoring()}

    async def _follow(self, action, urls=None, continue_with=None, when=None, mode=None, *, project=None):
        if action == "list":
            if urls or continue_with or when or mode:
                raise ValueError("查看关注只需要 action")
            items = [
                {"url": WorkRef.parse(w["ref_key"]).web_url, "waiting": w["target_id"].startswith("personal:"),
                 "when": "merged" if w["intent"] == "dependency" else "activity", "mode": w["follow_mode"]}
                for w in await asyncio.to_thread(self.store.list_watches) if w["target_id"].startswith(("personal:", "notify:"))
            ]
            return {"ok": True, "items": items[:30], "total": len(items), **self._monitoring()}
        if (action not in ("add", "remove") or not isinstance(urls, list) or not 1 <= len(urls) <= 20
                or not all(isinstance(url, str) and url.strip() for url in urls)):
            raise ValueError("请提供 1 到 20 个合并请求或议题链接")
        if action == "remove" and (when or mode or continue_with):
            raise ValueError("取消关注只需要链接")
        mode = mode or ("continuous" if project else "once")
        if mode not in ("once", "continuous") or when not in (None, "activity", "merged"):
            raise ValueError("无效的关注条件")
        if continue_with and (project or mode != "once" or len(urls) != 1):
            raise ValueError("后续动作仅适用于主会话的一次性单条关注")
        items = []
        for raw in dict.fromkeys(urls):
            try:
                ref = self._parse_ref(raw)
                condition = when or ("activity" if project or mode == "continuous" or ref.kind == "issue" else "merged")
                async with self._follow_lock:
                    item = await self._follow_one(action, ref, project, condition, mode, continue_with)
                items.append({"url": ref.web_url, **item})
            except (ValueError, PluginHttpError, OSError, RuntimeError) as exc:
                items.append({"url": raw, "status": "failed", "error": safe_text(str(exc))[:180] or "未能建立关注"})
        failed = [i for i in items if i["status"] in ("failed", "conflict")]
        result = {"ok": not failed, "items": items, **self._monitoring()}
        if failed:
            result["error"] = failed[0]["error"]
            result["skipped"] = "watch_not_confirmed"
        if action == "remove":
            result["removed"] = not failed
        self._invalidate_digest()
        return result

    async def _follow_one(self, action, ref, project, when, mode, continuation):
        old = await asyncio.to_thread(self.store.find_watch, ref.key)
        if old:
            target = old["target_id"]
            ours = (target.removeprefix("project:") == project if project
                    else target.startswith(("personal:", "notify:")))
            if not ours:
                return {"status": "conflict", "error": "此对象已有其他会话跟进，未变更原关注"}
        if action == "remove":
            if not old:
                return {"status": "absent"}
            if target.startswith("personal:") and not await asyncio.to_thread(self.ctx.continuations.cancel, target.split(":")[1]):
                raise ValueError("暂时无法取消，请重试")
            await asyncio.to_thread(self.store.remove_watch, ref.key, target_id=target)
            return {"status": "removed", "ref_key": ref.key}
        if when == "merged" and ref.kind != "mr":
            raise ValueError("议题不能等待合入，请关注动态")
        intent = "dependency" if when == "merged" else ("own_pr" if ref.kind == "mr" else "delegate")
        if old:
            if (continuation or old["intent"] != intent or (old["follow_mode"] or "continuous") != mode):
                return {"status": "conflict", "error": "此会话已按其他条件关注，未覆盖原关注或后续动作"}
        else:
            if project:
                target = "project:" + project
            else:
                target = "personal:" + continuation if continuation else "notify:" + uuid4().hex
            await self.sensor.bind(target, ref, intent=intent, follow_mode=mode)
        return {"status": "active", "when": when, "mode": mode, "waiting": target.startswith("personal:")}

    async def _project_follow(self, data, action):
        pid = data["target_id"].removeprefix("project:")
        try:
            result = await self._follow(action, data.get("urls"), when=data.get("when"),
                                        mode=data.get("follow_mode"), project=pid)
        except ValueError as exc:
            result = {"ok": False, "error": safe_text(str(exc))[:180], "items": []}
        removed = [i["ref_key"] for i in result["items"] if i["status"] == "removed"]
        await self._publish_watch_summaries({"project:" + pid}, removed=removed,
                                            receipt={"request_id": data["request_id"], "result": result})

    async def invoke_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        assert self.store is not None and self.sensor is not None
        try:
            if name == "follow_git":
                if set(args) - {"action", "urls", "continue_with", "when", "mode"}:
                    raise ValueError("关注归属由当前会话确定")
                return await self._follow(**args)
            if name == "poll_external":
                result = await self.sensor.poll_once()
                if result.get("new_events"):
                    self._invalidate_digest()
                await self._publish_watch_summaries()
                response = {k: result[k] for k in ("ok", "new_events", "error") if k in result}
                if not response.get("ok"):
                    response["skipped"] = "poll_unavailable"
                return response
            return {"ok": False, "skipped": "invalid_tool", "error": safe_text(f"未知工具：{name}")}
        except (PluginHttpError, TimeoutError) as exc:
            return {"ok": False, "skipped": "upstream", "error": safe_text(str(exc))}
        except ValueError as exc:
            return {"ok": False, "skipped": "invalid_arguments", "error": safe_text(str(exc))}

    async def sync_now(self) -> ActionResult:
        if self.sensor is None:
            return ActionResult(False, error="插件正在启动，请稍后重试")
        problem = self._platform_problem()
        if not self.sensor.sources:
            return ActionResult(False, error=problem)
        res = await self.sensor.poll_once()
        if res.get("new_events"):
            self._invalidate_digest()
        await self._publish_watch_summaries()
        failed = len(self.sensor.failed_refs)
        if problem or not res["ok"] or failed:
            reason = f"有 {failed} 个关注项检查失败。" if failed else "部分动态检查失败。"
            return ActionResult(False, error=problem or reason + "请检查网络、账号权限和仓库地址。")
        return ActionResult(
            True,
            f"检查完成，发现 {res['new_events']} 条新动态。",
            data=res,
        )

    async def test_connection(self) -> ActionResult:
        if self.sensor is None:
            return ActionResult(False, error="插件正在启动，请稍后重试")
        sources = list(self.sensor.sources.values())
        problem = self._platform_problem()
        if not sources:
            return ActionResult(False, error=problem)
        results = await asyncio.gather(
            *(src.probe_identity() for src in sources), return_exceptions=True
        )
        lines = [problem] if problem else []
        failed = bool(problem)
        for src, user in zip(sources, results, strict=True):
            if not isinstance(user, str) or not user:
                failed = True
                lines.append(f"{src.host} 未能确认账号，请检查地址、网络和访问令牌")
            else:
                lines.append(f"已连接 {src.host}（@{user}）")
        message = safe_text("；".join(lines))
        return ActionResult(False, error=message) if failed else ActionResult(True, message)

    def get_status_panel(self) -> dict[str, Any]:
        counts = self.store.counts() if self.store else {"watches": 0, "pending": 0, "unassigned": 0}
        if not self.sensor:
            return {"summary": "插件正在启动，请稍后重试。"}
        names = {"gitlab": "GitLab", "github": "GitHub"}
        platforms = "、".join(names.get(kind, kind) for kind, _ in self.sensor.sources)
        parts = ["已配置 " + platforms] if platforms else []
        if problem := self._platform_problem():
            parts.append(problem)
        if platforms:
            parts.append(f"后台每 {self._poll_delay()} 秒检查一次" if self.ctx.config.get("poll_enabled")
                         else "后台检查已关闭")
        if counts["watches"]:
            parts.append(f"正在关注 {counts['watches']} 个议题或合并请求")
        if counts["pending"]:
            parts.append(f"{counts['pending']} 条动态尚未确认收到（其中 {counts['unassigned']} 条未关联会话）")
        if self.sensor.last_error or self.sensor.failed_refs:
            parts.append("上次检查未全部成功，请检查网络和账号权限。")
        return {"summary": " · ".join(parts)}

    async def collect_digest(self, request: DigestRequest) -> DigestItem | None:
        if request.scope not in ("daily", "weekly"):
            return None
        counts = (
            await asyncio.to_thread(self.store.counts)
            if self.store
            else {"watches": 0, "pending": 0, "unassigned": 0}
        )
        return DigestItem(
            section_id="forge_collab",
            title="Git 协作",
            status="ok" if counts["watches"] else "empty",
            summary=(f"跟进中 {counts['watches']} 个议题或合并请求，待处理 {counts['pending']} 条动态"),
        )
