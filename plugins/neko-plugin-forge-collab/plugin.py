"""Neko plugin entry: generic GitLab/GitHub async external collaboration sensor."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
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

from .forge import inbox
from .forge.sensor import (
    ACTION_DEFAULTS,
    DEFAULT_BOTS,
    BatchTooLarge,
    ForgeSensor,
    _tag,
    event_action,
    format_leader_batch,
    stale_direct_notification,
)
from .forge.sources import AiOrgPresence, GitHubSource, GitLabSource, _clean_host
from .forge.store import ForgeStore
from .forge.types import (
    INTENTS,
    ForgeSource,
    Intent,
    SourceKey,
    WorkRef,
    is_commit_sha,
    parse_timestamp,
    parse_url,
    safe_text,
)

logger = logging.getLogger(__name__)
_INBOX_PR_HEAD_LIMIT = 100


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
    if event["kind"] == "inbox_item" and payload.get("excerpt"):
        summary += " · " + safe_text(payload["excerpt"])
    if payload.get("review_state"):
        # Partial retries are reconstructed from changes alone by the recipient.
        link = safe_text(payload.get("url") or "")
        if len(link) <= 160:
            summary = f"{link} {summary}".strip()
        summary += " " + (payload.get("review_excerpt") or "")
    return summary.strip()[:300]


def _followup_title(events):
    if all(e["event_key"].startswith("ci_success:") for e in events):
        return "自动检查已通过"
    actions = {event_action(e) for e in events}
    if len(actions) == 1:
        return {
            "action_merged": "合并请求已合入",
            "action_closed": "已关闭",
            "action_self_commit": "已推送新提交",
        }.get(next(iter(actions)), "Git 有新动态")
    return "Git 有新动态"


def _event_policy(event, config, mode):
    action = event_action(event)
    default = ACTION_DEFAULTS.get(action, "analyze")
    policy = config.get(action, default) if action else default
    if policy not in ("analyze", "notify", "ignore"):
        policy = default
    if policy == "analyze" and (mode == "continuous" or event["payload"].get("reminder_only")):
        return "notify"
    return policy


class ForgeCollabPlugin(PluginBase):
    store: ForgeStore | None = None
    sensor: ForgeSensor | None = None
    _poll_task: asyncio.Task | None = None
    _stop_event: asyncio.Event | None = None

    def __init__(self, ctx):
        super().__init__(ctx)
        self._follow_lock = asyncio.Lock()
        self._requests = {}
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
                    "continuing": bool(w.get("followup_id")),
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
            username = str(cfg.get(prefix + "username") or "")
            usernames[key] = username.strip().removeprefix("@") if kind == "github" else username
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
            auto_review_ignore_paths=cfg.get("auto_review_ignore_paths", ""),
            max_delivery_attempts=int(cfg.get("max_delivery_attempts") or 2),
            min_wakeup_interval_sec=int(cfg.get("min_wakeup_interval_sec", 300)),
            on_batch=self._deliver_batch,
            before_poll=self._sync_followups,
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
        question="", lead="", allow_custom=False, deep_link="",
    ):
        if self.ctx.attention is None or not events:
            return
        rev = self._next_card_revision(item_key)
        shown = self.ctx.attention.upsert(
            item_key, level="decision", revision=rev, title=title[:80],
            summary=inbox.summary(events), deep_link=deep_link, facts={"count": len(events)},
            decision=dict(title=title[:80], lead=lead, allow_custom=allow_custom,
                          question=question or f"这 {len(events)} 条通知要怎么处理？", options=options),
        )
        if shown is not False:
            return rev

    async def _deliver_batch(self, target_id: str, events: list[dict[str, Any]], message: str) -> bool | str:
        """Notify directly or hand a batch to its owner for acknowledgement."""
        event_keys = [e["event_key"] for e in events]
        if target_id.startswith(("personal:", "notify:")):
            watch = await asyncio.to_thread(self.store.find_watch, events[0]["ref_key"])
            if not watch or watch["target_id"] != target_id:
                return False
            ref = WorkRef.parse(watch["ref_key"])
            merge_only = watch["intent"] == "dependency"
            matched = [
                e for e in events
                if (not merge_only or e["kind"] == "mr_merged")
                and not (e["ref_key"] == ref.key and e["kind"] == "inbox_item"
                         and stale_direct_notification(ref.kind, e["payload"].get("action", ""), watch["last_state"],
                                                       object_only=e["payload"].get("object_only", False)))
            ]
            # A request queued before the terminal poll must not upgrade its state edge to analysis.
            if stale := set(event_keys) - {e["event_key"] for e in matched}:
                await asyncio.to_thread(self.store.mark_done, sorted(stale), target_id=target_id)
            mode = watch["follow_mode"]
            analyze_batch = False
            if mode in ("analyze", "continuous"):
                kept, ignored = [], []
                for event in matched:
                    policy = _event_policy(event, self.ctx.config, mode)
                    if policy == "ignore":
                        ignored.append(event["event_key"])
                    else:
                        kept.append(event)
                        analyze_batch |= policy == "analyze"
                if ignored and kept:
                    await asyncio.to_thread(self.store.mark_done, ignored, target_id=target_id)
                matched = kept
            if matched:
                link = f"[{_tag(ref)}]({ref.web_url})"
                prefix = link if len(link) <= 300 else _tag(ref)
                summary = (prefix + " · " + " / ".join(safe_text(e["summary"]) for e in matched))[:500]
                event_id = hashlib.sha256(matched[0]["event_key"].encode()).hexdigest()
                if analyze_batch and callable(getattr(self.ctx.attention, "analyze", None)):
                    facts = {"url": ref.web_url, "state": watch["last_state"], "checks": watch["last_ci_status"],
                             "changes": [_change_text(e) for e in matched]}
                    if ref.kind == "mr" and len(ref.key) <= 512:
                        facts["context_refs"] = [ref.key]
                        # Pin to this delivered batch, not a watch cursor advanced by a later poll.
                        if all(e["ref_key"] == ref.key for e in matched):
                            heads = [e["payload"] for e in matched if e["payload"].get("head_sha")]
                            prev = next((e["payload"]["prev_sha"] for e in matched if e["payload"].get("prev_sha")), "")
                            if heads:
                                last = heads[-1]
                                facts["review_context"] = {"reference": ref.key, "head_sha": last["head_sha"], "prev_sha": prev,
                                                           "head_repo": last.get("head_repo"), "author": last.get("pr_author")}
                                if is_commit_sha(base_sha := last.get("base_sha")):
                                    facts["review_context"]["base_sha"] = base_sha
                    if not await asyncio.to_thread(
                        self.ctx.attention.analyze, f"{target_id}:{event_id}", revision=1,
                        title="Git 关注有更新", summary=summary, facts=facts,
                    ):
                        return False
                elif mode == "once" and target_id.startswith("personal:"):
                    result = await asyncio.to_thread(self.ctx.continuations.signal, target_id.split(":")[1],
                        event_id=event_id, summary=summary)
                    if result == "retry":
                        return False
                else:
                    if not self.ctx.attention or self.ctx.attention.closed:
                        return False
                    if await asyncio.to_thread(self.ctx.attention.upsert, f"{target_id}:{event_id[:24]}", level="followup", revision=1,
                                               title=_followup_title(matched), summary=summary) is False:
                        return False
                if mode == "once":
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
                {"ref": e["ref_key"], "kind": e["kind"], "text": _change_text(e),
                 **({"followup_id": e["payload"]["followup_id"]} if e["payload"].get("followup_id") else {})}
                for e in events
            ]
        delivery_id = uuid4().hex
        payload["delivery_id"] = delivery_id
        if target_id.startswith("project:"):
            payload["project_id"] = target_id.removeprefix("project:")
            refs = {item.get("followup_id") for item in payload["changes"]}
            payload["followup_id"] = refs.pop() if len(refs) == 1 else None

        def fits():
            return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()) <= 65536

        if not fits():
            if len(events) > 1:
                raise BatchTooLarge
            # Preserve identity and the aligned change. Oversized links must not consume the budget.
            payload["message"] = format_leader_batch(target_id, [
                dict(events[0], payload=dict(events[0]["payload"], url=""))
            ])[:8000] + "（内容已截短）"
            if not fits():
                raise BatchTooLarge
        if not await asyncio.to_thread(
            self.store.mark_delivered, event_keys, target_id=target_id, delivery_id=delivery_id
        ):
            return False
        try:
            self.ctx.emit_domain_event("forge_collab.batch_ready", payload)
        except ValueError as exc:
            if len(events) > 1:
                await asyncio.to_thread(self.store.settle_delivery, target_id, event_keys, delivery_id, "split")
                raise BatchTooLarge from exc
            await asyncio.to_thread(self.store.settle_delivery, target_id, event_keys, delivery_id, "failed")
            return False
        return "published"

    async def on_delivery_settled(self, event: str, data: dict[str, Any]) -> None:
        """Project storage acknowledges receipt. Desktop threads acknowledge completion."""
        if self.store is None:
            return
        status = str(data.get("status") or "")
        keys = [str(k) for k in (data.get("event_keys") or []) if isinstance(k, str) and k]
        target_id = str(data.get("target_id") or "").strip()
        if not target_id:
            return
        revision = data.get("reset_revision")
        if revision is not None:
            if (status not in {"archived", "unarchived"} or data.get("event_keys") != [] or data.get("delivery_id")
                    or type(revision) is not int or revision < 1 or not target_id.startswith("project:")
                    or safe_text(target_id) != target_id):
                return
            await asyncio.to_thread(self.store.reset_project_watches, target_id, revision, archived=status == "archived")
            self._invalidate_digest()
            self.ctx.emit_domain_event("forge_collab.watches_updated",
                                       dict(project_id=target_id.removeprefix("project:"), reset_revision=revision))
            return
        if status == "archived" and data.get("event_keys") == [] and not data.get("delivery_id"):
            # Explicit project lifecycle broadcast, independent of any batch.
            await asyncio.to_thread(self.store.archive_target, target_id)
            self._invalidate_digest()
        elif status == "unarchived" and data.get("event_keys") == [] and not data.get("delivery_id"):
            await asyncio.to_thread(self.store.unarchive_target, target_id)
            self._invalidate_digest()
        elif status in {"missing", "accepted", "done", "failed", "unavailable", "archived"} and await asyncio.to_thread(
            self.store.settle_delivery, target_id, keys, data.get("delivery_id"), status
        ):
            self._invalidate_digest()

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

    async def _request(self, topic, **payload):
        rid = str(uuid4())
        future = asyncio.get_running_loop().create_future()
        self._requests[topic, rid] = future
        try:
            if self.ctx.emit_domain_event(f"forge_collab.{topic}_requested", dict(payload, request_id=rid)):
                return await asyncio.wait_for(future, 1.5)
        except (TimeoutError, ValueError, RuntimeError, OSError):
            pass
        finally:
            self._requests.pop((topic, rid), None)
        return {}

    def _receipt(self, topic, data):
        # Terminal hooks only complete a waiter. The caller owns any subsequent publish.
        future = self._requests.get((topic, data.get("request_id")))
        if future and not future.done():
            future.set_result(data)

    async def on_match_resolved(self, event, data):
        self._receipt("match", data)

    async def on_intake_resolved(self, event, data):
        self._receipt("intake", data)

    def _inbox_cards(self):
        return json.loads(self.store.get_meta("inbox_cards", "{}"))

    async def fetch_event_context(self, reference: str, context=None) -> dict | None:
        """Optional host-only SDK hook; never registered as a model-facing tool."""
        ref = self._parse_ref(reference)
        if ref.kind != "mr" or ref.iid < 1 or not self.sensor:
            return None
        return await self.sensor.source_for(ref).fetch_review_context(ref, context)

    async def _inbox_snapshots(self, keys):
        limit = asyncio.Semaphore(3)

        async def current(key):
            try:
                ref = WorkRef.parse(key)
                source = self.sensor.source_for(ref)
                async with limit, asyncio.timeout(3):
                    snap = await source.fetch_item(ref)
                return inbox.snapshot_facts(snap)
            except Exception:
                return {"state": "unknown"}

        return dict(zip(keys, await asyncio.gather(*(current(k) for k in keys)), strict=True))

    @staticmethod
    def _needs_terminal_check(event):
        payload = event["payload"]
        return payload.get("object_only") or payload.get("action") == "review_requested"

    async def _filter_terminal_notifications(self, fresh):
        snapshots = await self._inbox_snapshots({e["ref_key"] for e in fresh if self._needs_terminal_check(e)})
        stale = set()
        for event in fresh:
            if not self._needs_terminal_check(event):
                continue
            payload = event["payload"]
            ref = WorkRef.parse(event["ref_key"])
            if stale_direct_notification(ref.kind, payload.get("action", ""), snapshots[ref.key]["state"],
                                         object_only=payload.get("object_only", False)):
                stale.add(event["event_key"])
        if stale:
            await asyncio.to_thread(self.store.dismiss_unassigned, sorted(stale))
            fresh = [e for e in fresh if e["event_key"] not in stale]
        return fresh, snapshots

    async def _filter_github_self_activity(self, fresh, snapshots, seen):
        groups = {}
        for event in fresh:
            if event["kind"] != "inbox_item" or not event["ref_key"].startswith("github:"):
                continue
            ref = WorkRef.parse(event["ref_key"])
            source = self.sensor.sources.get((ref.forge, ref.host))
            if ref.kind == "mr" and isinstance(source, GitHubSource):
                groups.setdefault(ref, (source, []))[1].append(event)
        if not groups:
            return fresh

        snapshots.update(await self._inbox_snapshots({ref.key for ref in groups} - snapshots.keys()))
        heads = json.loads(await asyncio.to_thread(self.store.get_meta, "inbox_pr_heads", "{}"))
        limit = asyncio.Semaphore(3)

        async def identity(source):
            me = await self.sensor.ensure_identity(source)
            return me if safe_text(me) == me else ""

        sources = list(dict.fromkeys(source for source, _ in groups.values()))
        identities = dict(zip(sources, await asyncio.gather(*(identity(source) for source in sources)), strict=True))

        async def inspect(ref, source, events):
            current = snapshots[ref.key]
            head = current.get("head_sha", "")
            times = {parse_timestamp(event["created_at"]) for event in events}
            if not is_commit_sha(head) or None in times:
                return ref.key, None, []
            me = identities[source]
            previous = heads.get(ref.key, {})
            before = parse_timestamp(previous.get("notified_at")) if me and previous.get("login") == me else None
            if before is not None and before < min(times):
                current["head_changed"] = previous["head_sha"] != head
            since = before if (current.get("head_changed") is False and len(times) == 1
                               and previous.get("draft") is current["draft"]
                               and current["state"] == "opened") else None
            newest = max(times).astimezone(UTC)
            try:
                async with limit, asyncio.timeout(4):
                    activity, only_self, boundary = await source.fetch_pr_activity(
                        ref, head, me, since=since, seen_at_boundary=previous.get("activity_ids", []), notified_at=newest,
                    )
            except (PluginHttpError, ValueError, OSError, TimeoutError):
                return ref.key, None, []
            current.update(activity)
            checkpoint = (dict(head_sha=head, login=me, draft=current["draft"],
                               notified_at=newest.isoformat(), activity_ids=boundary)
                          if me and (before is None or newest > before) else None)
            # Object-only mentions explicitly point to the PR itself, not a comment.
            skip = [e["event_key"] for e in events if not e["payload"].get("object_only")] if only_self else []
            return ref.key, checkpoint, skip

        skipped = set()
        changed = False
        for key, checkpoint, skip in await asyncio.gather(*(inspect(ref, *group) for ref, group in groups.items())):
            if checkpoint:
                heads[key] = checkpoint
                changed = True
            skipped.update(skip)
        if changed or skipped:
            seen.update(skipped)
            retained = sorted(heads, key=lambda k: heads[k]["notified_at"], reverse=True)[:_INBOX_PR_HEAD_LIMIT]
            # Save the observation and its suppressed keys together. On a retry,
            # a newer observation can never suppress an older still-pending key.
            await asyncio.to_thread(self.store.save_inbox_pr_observations, seen, {k: heads[k] for k in retained})
        return [e for e in fresh if e["event_key"] not in skipped]

    async def _prepare_analysis(self, fresh, seen):
        # Match using local project goals, never a target suggested by the notification.
        # Keep one match request and at most twelve status lookups per poll.
        # Later objects stay unseen until a subsequent poll can match them.
        keys = list(dict.fromkeys(e["ref_key"] for e in fresh))[:inbox.ANALYSIS_BATCH_SIZE]
        fresh, snapshots = await self._filter_terminal_notifications([e for e in fresh if e["ref_key"] in keys])
        fresh = await self._filter_github_self_activity(fresh, snapshots, seen)
        if not fresh:
            return []
        selected = list({e["ref_key"]: inbox.describe(e) for e in fresh}.values())
        response = await self._request("match", refs=selected, projects_only=True)
        matches = response.get("matches", {})
        for ref in selected:
            project = matches.get(ref["key"], {}).get("goal_project")
            if isinstance(project, str) and re.fullmatch(r"proj-[a-f0-9]{32}", project):
                group = [e["event_key"] for e in fresh if e["ref_key"] == ref["key"]]
                await asyncio.to_thread(self.store.reassign_events, group, "project:" + project)
        pending = {e["event_key"] for e in await asyncio.to_thread(self.store.unassigned_events)}
        fresh = [e for e in fresh if e["event_key"] in pending]

        snapshots.update(await self._inbox_snapshots({e["ref_key"] for e in fresh} - snapshots.keys()))
        for event in fresh:
            event["current"] = snapshots[event["ref_key"]]
        return fresh

    def _submit_analysis(self, analyze, pending, seen):
        try:
            if not analyze(pending["key"], revision=1, **pending["data"]):
                return False
        except Exception as exc:
            logger.warning("Git 通知分析暂未确认，稍后重试（%s）", type(exc).__name__)
            return False
        seen.update(pending["members"])
        self.store.finish_analysis(seen)
        return True

    def _analyze_unassigned(self, analyze, fresh, seen):
        for rows in inbox.by_ref(fresh).values():
            offset = 0
            while offset < len(rows):
                data = inbox.analysis(rows[offset:offset + inbox.ANALYSIS_BATCH_SIZE])
                end = offset + data["facts"]["count"]
                batch = [e["event_key"] for e in rows[offset:end]]
                identity = hashlib.sha256(json.dumps(sorted(batch)).encode()).hexdigest()
                pending = dict(key=f"inbox:{identity}", members=batch, data=data)
                self.store.set_meta("inbox_analyzing", json.dumps(pending))
                if not self._submit_analysis(analyze, pending, seen):
                    return
                offset = end

    async def _publish_unassigned(self, events, *, manual=False):
        """Analyze new direct notifications without consuming the manual inbox."""
        if not self.ctx.attention:
            return
        seen = set(json.loads(await asyncio.to_thread(self.store.get_meta, "inbox_seen", "[]")))
        keys = [e["event_key"] for e in events]
        cards = await asyncio.to_thread(self._inbox_cards)
        for card in cards.values():
            if card.get("keys") and not card["target"] and not set(card["keys"]).issubset(keys):
                await asyncio.to_thread(self._retire_cards, cards)
                break
        analyze = getattr(self.ctx.attention, "analyze", None)
        pending = json.loads(await asyncio.to_thread(self.store.get_meta, "inbox_analyzing", "[]"))
        if pending and isinstance(pending, dict):
            # Recover before matching new arrivals, even if every member has been dismissed.
            if not callable(analyze) or not await asyncio.to_thread(self._submit_analysis, analyze, pending, seen):
                return
        if seen == set(keys):
            return
        fresh = [e for e in events if e["event_key"] not in seen and inbox.priority(e)]
        if fresh:
            if callable(analyze):
                seen.intersection_update(keys)
                ready = await self._prepare_analysis(fresh, seen)
                if ready:
                    await asyncio.to_thread(self._analyze_unassigned, analyze, ready, seen)
                else:
                    await asyncio.to_thread(self.store.set_meta, "inbox_seen", json.dumps(sorted(seen)))
                return
            # Older hosts also suppress stale review requests and object-only mentions.
            object_refs = list(dict.fromkeys(e["ref_key"] for e in fresh if self._needs_terminal_check(e)))
            deferred = set(object_refs[inbox.ANALYSIS_BATCH_SIZE:])
            if deferred:
                deferred_keys = {e["event_key"] for e in fresh
                                 if self._needs_terminal_check(e) and e["ref_key"] in deferred}
                keys = [key for key in keys if key not in deferred_keys]
                fresh = [e for e in fresh if e["event_key"] not in deferred_keys]
            fresh, _ = await self._filter_terminal_notifications(fresh)
        if fresh:
            title, summary = inbox.digest(fresh)
            if not await asyncio.to_thread(
                self.ctx.attention.upsert, "notice:inbox", level="followup",
                revision=await asyncio.to_thread(self._next_card_revision, "notice:inbox"),
                title=title, summary=summary, facts={"batch": hashlib.sha256(json.dumps(keys).encode()).hexdigest()},
            ):
                return
        await asyncio.to_thread(self.store.set_meta, "inbox_seen", json.dumps(keys))

    async def _mail(self):
        failed = await asyncio.to_thread(
            self.store.exhausted_events, max_attempts=self.sensor.max_delivery_attempts,
            redeliver_after_sec=self.sensor.redeliver_after_sec,
        )
        return await asyncio.to_thread(self.store.unassigned_events) + failed

    async def _show_inbox(self, events, start=0):
        groups = inbox.grouped(events)
        if len(groups) == 1:
            return await self._show_item(next(iter(groups.values())))
        key = f"unassigned:page:{start}"
        page = list(groups)[start:start + inbox.PAGE_SIZE]
        options = {f"open_{i}": ref for i, ref in enumerate(page, start + 1)}
        rev = await asyncio.to_thread(
            self._upsert_decision_card, key, events=[inbox.preview(groups[k]) for k in reversed(page)],
            **inbox.menu(groups, start),
        )
        if not rev:
            return None
        return {key: dict(rev=rev, entries=options, next=start + len(page))}

    async def _show_item(self, rows):
        key = inbox.item_key(rows[-1]["ref_key"])
        target = rows[-1]["target_id"]
        match = None
        if not target:
            matches = (await self._request("match", refs=[inbox.describe(rows[-1])])).get("matches")
            match = matches.get(rows[-1]["ref_key"]) if isinstance(matches, dict) else None
        params, targets = inbox.decision(
            key, rows, match, can_review=callable(getattr(self.ctx.attention, "analyze", None))
        )
        rev = await asyncio.to_thread(self._upsert_decision_card, key, events=rows, **params)
        if not rev:
            return None
        return {key: dict(rev=rev, keys=[e["event_key"] for e in rows], targets=targets, target=target)}

    def _retire_cards(self, cards):
        for key, card in cards.items():
            self.ctx.attention.resolve(key, revision=card["rev"], summary="通知仍保存在 Git 收件箱。")
        self.store.set_meta("inbox_cards", "{}")

    async def open_inbox(self) -> ActionResult:
        if not self.sensor or not self.ctx.attention:
            return ActionResult(False, error="Git 收件箱暂不可用。")
        async with self.sensor._dispatch_lock:
            events = await self._mail()
            cards = await asyncio.to_thread(self._inbox_cards)
            if cards:
                await asyncio.to_thread(self._retire_cards, cards)
            if not events:
                return ActionResult(True, "没有待处理的 Git 通知。")
            cards = await self._show_inbox(events)
            if not cards:
                return ActionResult(False, error="暂时无法打开，请重试。")
            await asyncio.to_thread(self.store.set_meta, "inbox_cards", json.dumps(cards))
            return ActionResult(True, "已在主会话打开 Git 收件箱。")

    async def _intake(self, rows, action):
        ref = WorkRef.parse(rows[-1]["ref_key"])
        async with self._follow_lock:
            watch = await asyncio.to_thread(self.store.find_watch, ref.key)
            if watch:
                # A concurrent follow wins. Never send a card to a different destination.
                return False
            # Validate access and establish the cursor before creating a project.
            baseline = await self.sensor.inbox_baseline(ref)
            if baseline["snapshot"].state in ("merged", "closed"):
                return None
            reply = await self._request("intake", ref=inbox.describe(rows[-1]),
                intake_id=hashlib.sha256(rows[0]["event_key"].encode()).hexdigest(), **action)
            target = reply.get("target_id", "")
            if action["action"] == "create_project":
                valid = re.fullmatch(r"project:proj-[a-f0-9]{32}", target)
            elif action["action"] == "assign_project":
                valid = target == "project:" + action["project_id"]
            else:
                valid = target == "thread:" + action["thread_id"]
            if not valid:
                return False
            watch = await asyncio.to_thread(self.store.upsert_watch, ref, target, **baseline)
            target = watch["target_id"]
            if not await asyncio.to_thread(self.store.reassign_events, [e["event_key"] for e in rows], target):
                return False
        await self._publish_watch_summaries({target})
        return target

    async def _resolve_inbox(self, key, option, text, mode, revision):
        target = None
        result = {"ok": True}
        cards = await asyncio.to_thread(self._inbox_cards)
        card = cards.get(key)
        if not card or card["rev"] != revision:
            return {"ok": False}, None
        next_cards = {}
        if mode in ("cancel", "dismiss") or option == "later":
            result["feedback"] = "已保留在 Git 收件箱。"
        elif "entries" in card:
            events = await self._mail()
            groups = inbox.grouped(events)
            if option == "next" and card["next"] < len(groups):
                next_cards = await self._show_inbox(events, card["next"])
            elif (selected := card["entries"].get(option)) in groups:
                next_cards = await self._show_item(groups[selected])
            if not next_cards:
                return {"ok": False}, None
            result["feedback"] = "已打开所选通知。" if option != "next" else "已显示下一页。"
        else:
            keys = set(card["keys"])
            rows = [e for e in await self._mail()
                    if e["event_key"] in keys and e["target_id"] == card["target"]]
            if not rows or len(rows) != len(keys):
                return {"ok": False}, None
            action = None if option == "bind_thread" else card["targets"].get(option)
            if mode == "custom":
                sid = re.fullmatch(r"(?i)[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", text.strip())
                if inbox.clear_requested(text, rows[-1]):
                    option = "dismiss"
                elif sid and card["targets"]:
                    action = dict(action="wake_codex_thread", thread_id=sid[0].lower())
                else:
                    return {"ok": False, "error": "请选择处理方式，或填写“清除”或完整的 Codex 会话 ID。"}, None
            elif mode != "option":
                return {"ok": False}, None
            if card["target"]:
                if option == "retry":
                    await asyncio.to_thread(self.store.reset_for_retry, card["keys"])
                    target = card["target"]
                    result["feedback"] = "已安排重新投递。"
                elif option == "dismiss":
                    await asyncio.to_thread(self.store.mark_done, card["keys"], target_id=card["target"])
                    result["feedback"] = "已忽略这批通知，未取消后续关注。"
                else:
                    return {"ok": False}, None
            elif option in ("dismiss", "review_in_chat"):
                if option == "review_in_chat":
                    excerpts = inbox.review_prompt(rows)
                    analyze = getattr(self.ctx.attention, "analyze", None)
                    if not callable(analyze) or not await asyncio.to_thread(
                        analyze, "review:" + key, revision=revision, title="评审通知摘录",
                        summary="", facts={"excerpts": excerpts}, review_only=True,
                    ):
                        return {"ok": False}, None
                    result["feedback"] = "已安排评审这批通知摘录。"
                else:
                    result["feedback"] = "已清除本次本地提醒，未修改 Git 平台。"
                await asyncio.to_thread(self.store.dismiss_unassigned, card["keys"])
            elif action:
                target = await self._intake(rows, action)
                if target is None:
                    result["feedback"] = "该事项已合并或关闭，未建立关注。通知保留在 Git 收件箱。"
                elif not target:
                    return {"ok": False}, None
                else:
                    name = "Codex 会话" if target.startswith("thread:") else "项目"
                    result["feedback"] = f"已关联{name}（{target.split(':')[-1][:12]}），已安排投递并持续跟进。"
            else:
                return {"ok": False}, None
        await asyncio.to_thread(self.store.set_meta, "inbox_cards", json.dumps(next_cards))
        self._invalidate_digest()
        return result, target

    async def _publish_exhausted(self, events: list[dict[str, Any]]) -> None:
        if not self.ctx.attention:
            return
        # One notice per affected destination until a delivery succeeds.
        new = set()
        for target in {e["target_id"] for e in events}:
            if not await asyncio.to_thread(self.store.has_meta, "failed:" + target):
                new.add(target)
        if not new:
            return
        rows = [e for e in events if e["target_id"] in new]
        if await asyncio.to_thread(
            self.ctx.attention.upsert, "notice:failed", level="followup",
            revision=await asyncio.to_thread(self._next_card_revision, "notice:failed"),
            title=f"{len(new)} 个会话未收到 Git 通知",
            summary=inbox.lead(rows) + "。可从 Git 协作设置打开收件箱，重新投递或忽略本次通知。",
            facts={"batch": hashlib.sha256(json.dumps([r["event_key"] for r in rows]).encode()).hexdigest()},
        ):
            for target in new:
                await asyncio.to_thread(self.store.set_meta, "failed:" + target, "1")

    async def resolve_attention_decision(
        self, item_key, *, option_id, resolution_text, mode, expected_revision
    ):
        if self.store is None:
            return {"ok": False}
        if item_key.startswith("unassigned:"):
            try:
                async with self.sensor._dispatch_lock:
                    result, target = await self._resolve_inbox(
                        item_key, option_id, resolution_text or "", mode, expected_revision)
            except (ValueError, PluginHttpError, TimeoutError, OSError, RuntimeError):
                return {"ok": False, "error": "无法核实最新状态或接收会话，请检查连接后重新打开 Git 收件箱。"}
            if target:
                await self.sensor._dispatch_pending(immediate=target)
            return result
        return {"ok": False}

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
        if self.ctx.attention and not await asyncio.to_thread(self.store.has_meta, "manual_inbox"):
            await asyncio.to_thread(self._retire_cards, self._inbox_cards())
            await asyncio.to_thread(self.ctx.attention.resolve, "exhausted:delivery",
                                    summary="请在 Git 收件箱中查看投递失败的通知。")
            for key in await asyncio.to_thread(self.store.legacy_batch_cards):
                await asyncio.to_thread(self.ctx.attention.resolve, key, summary="请在 Git 收件箱中查看通知。")
            # An outage already reported by the previous build must not alert again on upgrade.
            for target in {e["target_id"] for e in await self._mail() if e["target_id"]}:
                await asyncio.to_thread(self.store.set_meta, "failed:" + target, "1")
            await asyncio.to_thread(self.store.set_meta, "manual_inbox", "1")
        if self.ctx.attention and self.store.has_meta("card_rev:unassigned:inbox"):
            await asyncio.to_thread(self.ctx.attention.resolve, "unassigned:inbox", summary="请在 Git 收件箱中查看通知。")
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
            for row in items:
                row.pop("pending_followup", None)
                row.pop("followup_id", None)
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
            res = await self.sensor.poll_once(manual=True)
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
            row.pop("followup_id", None)
            row.pop("pending_followup", None)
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
        if mode not in ("once", "continuous", "analyze") or (project and mode == "analyze") or when not in (None, "activity", "merged"):
            raise ValueError("无效的关注条件")
        if continue_with and (project or mode != "once" or len(urls) != 1):
            raise ValueError("后续动作仅适用于主会话的一次性单条关注")
        items = []
        for raw in dict.fromkeys(urls):
            try:
                ref = self._parse_ref(raw)
                condition = when or ("activity" if project or mode != "once" or ref.kind == "issue" else "merged")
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
        return {"status": "active", "when": when, "mode": mode, "waiting": target.startswith("personal:"),
                **({"ref_key": ref.key} if project else {})}

    async def _sync_followups(self, *, revocations_only=False):
        # Poll before taking event snapshots. A lost confirmation or revocation
        # acknowledgement leaves the same request available on the next poll.
        changes = await asyncio.to_thread(self.store.followup_changes)
        if revocations_only:
            changes = [item for item in changes if item["revoke"]]
        switched = set()
        for start in range(0, len(changes), 32):
            items = changes[start:start+32]
            reply = await self._request("intake", action="sync_followups", items=items)
            if "completed" not in reply:
                return
            for item in items:
                candidate = item["followup_id"]
                if candidate not in reply["completed"]:
                    continue
                if item["revoke"]:
                    await asyncio.to_thread(self.store.retire_followup, candidate)
                elif await asyncio.to_thread(self.store.confirm_followup, item["target_id"],
                                             item["request_id"], candidate):
                    switched.add(item["target_id"])
        if switched:
            await self._sync_followups(revocations_only=True)
            await self._publish_watch_summaries(switched)

    async def _project_follow(self, data, action):
        pid = data["target_id"].removeprefix("project:")
        staging = action == "add" and data.get("stage_followup") is True
        try:
            if staging:
                # Reject a cancelled or changed replay before _follow can recreate a watch.
                refs = [self._parse_ref(url).key for url in data.get("urls", [])]
                await asyncio.to_thread(self.store.prepare_followup, data["target_id"], refs,
                                        data["request_id"], replay_only=True)
            result = await self._follow(action, data.get("urls"), when=data.get("when"),
                                        mode=data.get("follow_mode"), project=pid)
        except ValueError as exc:
            result = {"ok": False, "error": safe_text(str(exc))[:180], "items": []}
        if staging and result["ok"]:
            refs = [i["ref_key"] for i in result["items"]]
            try:
                result["_followup_id"] = await asyncio.to_thread(
                    self.store.prepare_followup, data["target_id"], refs, data["request_id"])
                result["_followup_request_id"] = data["request_id"]
            except ValueError as exc:
                result.update(ok=False, error=str(exc))
        removed = [i["ref_key"] for i in result["items"] if i["status"] == "removed"]
        receipt = {"request_id": data["request_id"], "result": result}
        if removed:
            # Terminal receipts cannot emit another domain request. The project
            # revokes immediately, and the next poll retries any lost acknowledgement.
            changes = await asyncio.to_thread(self.store.followup_changes)
            receipt["revocations"] = [item["followup_id"] for item in changes
                                      if item["revoke"] and item["target_id"] == data["target_id"]][:40]
        await self._publish_watch_summaries({"project:" + pid}, removed=removed, receipt=receipt)

    async def invoke_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        assert self.store is not None and self.sensor is not None
        try:
            if name == "list_git_watches":
                if args:
                    raise ValueError("查看关注无需参数")
                return await self._follow("list")
            if name == "follow_git":
                if set(args) - {"action", "urls", "continue_with", "when", "mode"}:
                    raise ValueError("关注归属由当前会话确定")
                return await self._follow(**args)
            if name == "poll_external":
                result = await self.sensor.poll_once(manual=True)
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
        res = await self.sensor.poll_once(manual=True)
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
