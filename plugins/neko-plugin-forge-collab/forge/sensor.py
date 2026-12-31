"""Read-only, multi-source sensing, intent filtering and coalesced session wakeups."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from time import monotonic
from typing import Any

from neko_plugin_sdk import PluginHttpError

from .store import ForgeStore
from .types import (
    INTENTS,
    ForgeEvent,
    ForgeSource,
    InboxEntry,
    ItemSnapshot,
    NoteItem,
    PeerPresence,
    PeerStatus,
    SourceKey,
    WorkRef,
    owner_key,
    parse_timestamp,
    safe_text,
    valid_branch,
)

logger = logging.getLogger(__name__)


class BatchTooLarge(ValueError):
    """Retry with fewer events, keeping keys aligned with the rendered message."""


INBOX_EXCERPT_LIMIT = 1200
DEFAULT_BOTS = (
    "dependabot[bot], renovate[bot], codecov[bot], vercel[bot], github-actions[bot], netlify[bot]"
)
_GITHUB_IDENTITY_RETRY_SEC = 60
_MENTIONS = {"mentioned", "directly_addressed", "mention"}
_DIRECT = _MENTIONS | {"review_requested"}
_ATTENTION = {"unmergeable", "build_failed"}
_GUIDANCE = {
    "own_pr": (
        "核验评审意见和 CI 失败根因。",
        "在原会话授权范围内完成本地修复与验证。",
        "未经授权不推送、不远程回复、不合并。",
    ),
    "delegate": (
        "作为项目 Leader 在既有共识与授权内自主评审。",
        "逐项核实，一次答全问题，避免空回复。",
        "重大架构取舍或超授权操作再请用户拍板。",
    ),
    "dependency": (
        "上游依赖状态已变更，请按既定计划解锁下游任务。",
        "核实上游是否实际合入及对应版本。",
        "若仅关闭而未合入，不要误判依赖已满足。",
    ),
    "mention_only": (
        "有人在关联单中 @你，请核实是否需要回复。",
        "先核对原讨论和上下文。",
        "无需回复则保持静默。",
    ),
}
_REMINDER = {
    "own_pr": "核验评审与 CI，仅按授权修复验证，未经授权不推送、不回复、不合并。",
    "delegate": "按既有授权自主评审、一次答全，重大取舍或越权先请示。",
    "dependency": "核实上游状态，按计划解锁下游任务。",
    "mention_only": "核实 @你 的内容，无需回复则保持静默。",
}
_KIND_LABELS = {
    "comment_added": "新评论",
    "mr_discovered": "新 PR/MR",
    "mr_updated": "合并请求更新",
    "mr_attention": "需关注",
    "mr_merged": "已合入",
    "item_closed": "已关闭",
    "peer_hold": "对方等待",
    "inbox_item": "新通知",
}
_REVIEW_STATE_LABELS = {
    "CHANGES_REQUESTED": "请求修改",
    "APPROVED": "已批准",
    "COMMENTED": "已评审",
    "DISMISSED": "已撤销评审",
}
_ACTION_LABELS = {
    "mentioned": "提及了你",
    "directly_addressed": "直接提及了你",
    "mention": "提及了你",
    "review_requested": "请求你评审",
    "assigned": "指派给你",
    "assign": "指派给你",
    "build_failed": "CI 失败",
    "unmergeable": "存在合并冲突",
    "comment": "有新评论",
    "state_change": "状态已变更",
}
ACTION_DEFAULTS = {
    "action_merged": "notify",
    "action_closed": "notify",
    "action_self_commit": "notify",
    "action_commit_pushed": "analyze",
    "action_comment_mention": "analyze",
    "action_ci_failed": "analyze",
    "action_ci_passed": "notify",
}


def stale_direct_notification(kind: str, action: str, state: str, *, object_only: bool = False) -> bool:
    return state in ("merged", "closed") and (
        (kind == "mr" and action == "review_requested") or (object_only and action in _MENTIONS)
    )


def event_action(event: dict[str, Any]) -> str | None:
    match event["kind"]:
        case "mr_merged":
            return "action_merged"
        case "item_closed":
            return "action_closed"
        case "mr_discovered":
            return "action_commit_pushed"
        case "comment_added" | "peer_hold":
            return "action_comment_mention"
        case "mr_attention":
            return "action_ci_failed"
        case "inbox_item":
            action = event["payload"].get("action")
            if action in _ATTENTION:
                return "action_ci_failed"
            if action in _DIRECT | {"assign", "assigned"}:
                return "action_comment_mention"
        case "mr_updated":
            prefix = event["event_key"].partition(":")[0]
            if prefix == "new_commit":
                return "action_self_commit" if event["payload"].get("self_commit") else "action_commit_pushed"
            if prefix in ("ci_success", "mr_manual_ci"):
                return "action_ci_passed"
    return None


def _ignored_files(rows, patterns):
    if not rows:
        return False
    for row in rows:
        if not isinstance(row, dict):
            return False
        paths = [row.get("filename")]
        if row.get("status") == "renamed" or "previous_filename" in row:
            paths.append(row.get("previous_filename"))
        if not all(isinstance(path, str) and path and any(fnmatch.fnmatchcase(path, p) for p in patterns) for path in paths):
            return False
    return True


def _mentions_user(body: str, username: str) -> bool:
    return bool(
        username
        and re.search(rf"(?i)(?<![a-z0-9_])@{re.escape(username)}(?![a-z0-9_-]|\.[a-z0-9_])", body)
    )

def _infer(snap: ItemSnapshot, me: str) -> str:
    if snap.ref.kind == "mr":
        return "own_pr" if me and snap.author.lower() == me else "delegate"
    if me and snap.author and snap.author.lower() != me:
        return "mention_only"
    return "delegate"


def _tag(ref: WorkRef) -> str:
    marker = "!" if ref.forge == "gitlab" and ref.kind == "mr" else "#"
    return f"{ref.repo.rsplit('/', 1)[-1]}{marker}{ref.iid}"


def _clean_first_sentence(text: str, limit: int = 84) -> str:
    flat = " ".join(line.strip().lstrip("#>*- ") for line in text.splitlines() if line.strip())
    flat = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", flat)
    flat = re.sub(r"\s+", " ", flat.replace("`", "").replace("**", "")).strip()
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip(" ,.;:，。；：") + "…"


def _review_excerpt(body: str) -> str:
    # Review introductions are often boilerplate. Preserve section titles and
    # the first concrete change, without putting the entire review into a turn.
    text = safe_text(body)
    if len(text) <= 240:
        return _clean_first_sentence(text, 240)
    titles = re.findall(r"(?m)^(?:#{1,5}\s+|(?:[-*]|\d+\.)\s+\*\*)([^\n]+)", text)
    points = [_clean_first_sentence(t.split("**", 1)[0], 48) for t in titles[:6]]
    if len(points) < 3 and (bullet := re.search(r"(?m)^(?:[-*]|\d+\.)\s+([^\n]+)", text)):
        detail = _clean_first_sentence(bullet.group(1), 100)
        if not points or not any(detail.startswith(t) for t in points):
            points.append(detail)
    return "摘录：" + _clean_first_sentence(" / ".join(points) or text, 240)


def _batch_intents(events: list[dict[str, Any]]) -> tuple[str, ...]:
    intents = {(ev.get("payload") or {}).get("intent") or ev.get("intent") for ev in events}
    return tuple(intent for intent in INTENTS if intent in intents)


def format_leader_batch(
    target_id: str,
    events: list[dict[str, Any]],
    peer_notes: dict[str, PeerStatus] | None = None,
    woke_intents: set[str] | None = None,
) -> str:
    tags, rows = [], []
    for ev in events:
        payload = ev.get("payload") or {}
        kind = ev.get("kind")
        text = str(ev.get("summary") or "")
        try:
            ref = WorkRef.parse(str(ev.get("ref_key") or ""))
            tag = _tag(ref)
            text = text.replace(ref.repo, ref.repo.rsplit("/", 1)[-1])
            if tag not in tags:
                tags.append(tag)
        except ValueError:
            tag = ""
        if kind == "inbox_item" and payload.get("excerpt"):
            text += f" · @{payload.get('author') or '通知'}：{payload['excerpt']}"
        if kind == "comment_added":
            text = f"@{payload.get('author')} 评论 {tag}"
            if loc := payload.get("location"):
                text += f" ({loc})"
            if state := payload.get("review_state"):
                text += f"（{_REVIEW_STATE_LABELS.get(str(state).upper(), '已评审')}）"
            excerpt = payload.get("review_excerpt") or _clean_first_sentence(payload.get("excerpt") or "")
            if excerpt:
                text += f"：{excerpt}"
        label = f"[{_KIND_LABELS.get(kind, '动态')}]"
        if url := payload.get("url"):
            label += f"({url})"
        rows.append(f"- {label} {text or tag}")
    scope = " / ".join(tags[:3]) + (" 等" if len(tags) > 3 else "")
    lines = [f"[Git 更新] {scope}（{len(events)} 条）", *rows]
    if peer_notes:
        lines.append("对方状态：" + "; ".join(f"{k}: {v.compact()}" for k, v in peer_notes.items()))
    for intent in _batch_intents(events):
        guide = _REMINDER[intent] if intent in (woke_intents or ()) else "\n".join(_GUIDANCE[intent])
        lines.append(f"[{intent}] {guide}")
    return safe_text("\n".join(lines))


def _cursors(notes: list[NoteItem], ref: WorkRef, watch: dict[str, Any]) -> dict[str, int]:
    cursors = {k: watch.get(k, 0) for k in ("last_note_id", "last_review_note_id", "last_review_id")}
    for note in notes:
        key = "last_note_id"
        if note.review_state:
            key = "last_review_id"
        elif ref.forge == "github" and note.location:
            key = "last_review_note_id"
        cursors[key] = max(cursors[key], note.note_id)
    return cursors


class ForgeSensor:
    def __init__(
        self,
        store: ForgeStore,
        source: ForgeSource | None = None,
        *,
        sources: dict[SourceKey, ForgeSource] | None = None,
        self_username: str = "",
        usernames: dict[SourceKey, str] | None = None,
        ignored_bots: str | Iterable[str] = DEFAULT_BOTS,
        presence: PeerPresence | None = None,
        auto_review_ignore_paths: str = "",
        max_delivery_attempts: int = 2,
        redeliver_after_sec: int = 600,
        min_wakeup_interval_sec: int = 300,
        on_batch: Callable[[str, list[dict[str, Any]], str], Awaitable[bool | str]] | None = None,
        before_poll: Callable[[], Awaitable[None]] | None = None,
        on_unassigned: Callable[..., Awaitable[None]] | None = None,
        on_exhausted: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
    ):
        self.store = store
        # Fetch timestamps belong to observations, not document or binding changes.
        self.checked_at: dict[str, str] = {}
        self.failed_refs: set[str] = set()
        self.sources = sources if sources is not None else {}
        if source:
            self.sources[(source.forge, source.host)] = source
        self.usernames = {
            k: (usernames or {}).get(k, self_username).strip().lower() for k in self.sources
        }
        self._identity_retry_at: dict[SourceKey, float] = {}
        bots = ignored_bots.split(",") if isinstance(ignored_bots, str) else ignored_bots
        self.ignored_bots = {bot.strip().lower() for bot in bots if bot.strip()}
        self.ignore_paths = [p.strip() for p in auto_review_ignore_paths.split(",") if p.strip()]
        self.presence = presence
        self.max_delivery_attempts = max_delivery_attempts
        self.redeliver_after_sec = redeliver_after_sec
        self.min_wakeup_interval_sec = max(0, int(min_wakeup_interval_sec))
        self.before_poll = before_poll
        self.on_batch = on_batch
        self.on_unassigned = on_unassigned
        self.on_exhausted = on_exhausted
        self._poll_lock = asyncio.Lock()
        self._dispatch_lock = asyncio.Lock()
        self.last_error = ""
        self.consecutive_errors = 0

    @property
    def source(self) -> ForgeSource:
        """V1 single-source callers only. Routing always goes through the registry."""
        if len(self.sources) != 1:
            raise ValueError("请指定已启用的平台")
        return next(iter(self.sources.values()))

    @source.setter
    def source(self, value: ForgeSource):
        self.sources.clear()
        self.sources[(value.forge, value.host)] = value

    @property
    def self_username(self) -> str:
        return self.usernames.get((self.source.forge, self.source.host), "")

    @self_username.setter
    def self_username(self, value: str):
        self.usernames[(self.source.forge, self.source.host)] = value.strip().lower()

    def source_for(self, ref: WorkRef) -> ForgeSource:
        source = self.sources.get((ref.forge, ref.host))
        if not source:
            raise ValueError("链接所属平台未启用")
        return source

    async def ensure_identity(self, source: ForgeSource | None = None) -> str:
        source = source or self.source
        key = (source.forge, source.host)
        if user := self.usernames.get(key):
            return user
        github = source.forge == "github"
        if github and monotonic() < self._identity_retry_at.get(key, 0):
            return ""
        try:
            async with asyncio.timeout(3 if github else None):
                user = (await source.probe_identity()).strip().lower()
        except Exception as exc:
            logger.warning("Forge identity: %s", safe_text(str(exc) or type(exc).__name__)[:140])
            user = ""
        if github and not user:
            self._identity_retry_at[key] = monotonic() + _GITHUB_IDENTITY_RETRY_SEC
        self.usernames[key] = user
        return user

    async def _reviews(self, source, ref, cursor: int) -> tuple[list[NoteItem], bool]:
        if ref.kind != "mr":
            return [], True
        try:
            return await source.fetch_reviews_since(ref, cursor), True
        except PluginHttpError as exc:
            # PR reviews have their own permissions/cursor. Retry on the next
            # pass even if the item timestamp hasn't changed.
            logger.warning("Forge reviews: %s", safe_text(str(exc))[:140])
            return [], False

    async def _baseline(self, source, ref, *, require_reviews=False):
        notes = await source.fetch_notes_since(ref, 0)
        reviews, complete = await self._reviews(source, ref, 0)
        if require_reviews and not complete:
            raise ValueError("未能读取评审记录，请检查连接和读取权限后重试")
        return notes + reviews

    async def inbox_baseline(self, ref):
        source = self.source_for(ref)
        me = await self.ensure_identity(source)
        snap = await source.fetch_item(ref)
        if snap.state in ("merged", "closed"):
            return {"snapshot": snap}
        notes = await self._baseline(source, ref, require_reviews=True)
        return dict(snapshot=snap, intent=_infer(snap, me), follow_mode="continuous", **_cursors(notes, ref, {}))

    async def bind(
        self,
        target_id: str,
        ref: WorkRef,
        *,
        establish_baseline: bool = True,
        intent: str | None = None,
        follow_mode: str | None = None,
    ) -> dict[str, Any]:
        if (
            not target_id.strip()
            or safe_text(target_id) != target_id
            or (intent and intent not in INTENTS)
        ):
            raise ValueError("无效的订阅目标或意图")
        source = self.source_for(ref)
        snap = None
        notes = []
        if establish_baseline:
            me = await self.ensure_identity(source)
            snap = await source.fetch_item(ref)
            if follow_mode and snap.state == "merged":
                raise ValueError("该合并请求已合入，无需等待")
            intent = intent or _infer(snap, me)
            if intent != "dependency":
                notes = await self._baseline(source, ref, require_reviews=bool(follow_mode))
        row = await asyncio.to_thread(
            self.store.upsert_watch,
            ref,
            target_id,
            snapshot=snap,
            intent=intent or "",
            follow_mode=follow_mode,
            **_cursors(notes, ref, {}),
        )
        if snap:
            self.checked_at[ref.key] = datetime.now(UTC).isoformat()
            self.failed_refs.discard(ref.key)
        if snap and not follow_mode and ref.kind == "issue" and intent == "delegate":
            for mr in await self._children(source, snap, row, me):
                mr_notes = await self._baseline(source, mr.ref)
                await asyncio.to_thread(
                    self.store.upsert_watch,
                    mr.ref,
                    target_id,
                    snapshot=mr,
                    intent=_infer(mr, me),
                    parent_ref_key=ref.key,
                    auto_discovered=True,
                    **_cursors(mr_notes, mr.ref, {}),
                )
        return row

    async def _children(self, source, snap, watch, me) -> list[ItemSnapshot]:
        ref = snap.ref
        created = parse_timestamp(watch["item_created_at"] or snap.created_at)
        assignees = snap.assignees or json.loads(watch["assignees_json"])
        allowed = {a.lower() for a in assignees} | {me}
        children = []
        for mr in await source.fetch_related_mrs(ref):
            if (mr.ref.forge, mr.ref.host, mr.ref.repo) != (ref.forge, ref.host, ref.repo):
                continue
            mr_created = parse_timestamp(mr.created_at)
            if created and mr_created and mr_created < created:
                continue
            issues = {int(n) for n in re.findall(r"#(\d+)", mr.title)}
            if issues and ref.iid not in issues:
                continue
            if assignees and mr.author and mr.author.lower() not in allowed:
                continue
            if not await asyncio.to_thread(self.store.find_watch, mr.ref.key, include_ignored=True):
                children.append(mr)
        return children

    async def poll_once(self, *, manual=False) -> dict[str, Any]:
        async with self._poll_lock:
            if self.before_poll:
                await self.before_poll()
            # Forget errors for removed or disabled watches.
            if self.failed_refs or self.checked_at:
                rows = await asyncio.to_thread(self.store.list_watches)
                keys = {w["ref_key"] for w in rows if (w["forge"], w["host"]) in self.sources}
                self.failed_refs.intersection_update(keys)
                self.checked_at = {k: v for k, v in self.checked_at.items() if k in keys}
            sources = dict(self.sources)
            results = await asyncio.gather(
                *(self._poll_source(src) for src in sources.values()), return_exceptions=True
            )
            errors, count = [], 0
            for key, result in zip(sources, results, strict=True):
                if isinstance(result, BaseException):
                    errors.append(safe_text(f"{key[0]}:{key[1]} {result}")[:180])
                else:
                    added, error = result
                    count += added
                    if error:
                        errors.append(safe_text(f"{key[0]}:{key[1]} {error}")[:180])
            all_failed = bool(results) and len(errors) == len(results)
            delivered = []
            try:
                count += len(await self._poll_peer_holds())
            except Exception as exc:
                logger.warning("Forge presence: %s", safe_text(str(exc))[:140])
            try:
                delivered = await self._dispatch_pending(manual=manual)
                if self.on_exhausted:
                    exhausted = await asyncio.to_thread(
                        self.store.exhausted_events, max_attempts=self.max_delivery_attempts,
                        redeliver_after_sec=self.redeliver_after_sec,
                    )
                    if exhausted:
                        await self.on_exhausted(exhausted)
            except Exception as exc:
                errors.append(safe_text(str(exc))[:180])
            self.last_error = "; ".join(errors)
            # Never slow down a healthy platform because another one is down.
            self.consecutive_errors = self.consecutive_errors + 1 if all_failed else 0
            if errors:
                logger.warning("Forge poll: %s", self.last_error)
            return {
                "ok": not errors,
                "new_events": count,
                "delivered_targets": delivered,
                "counts": await asyncio.to_thread(self.store.counts),
                **({"error": self.last_error} if errors else {}),
            }

    async def _poll_branches(self, source: ForgeSource) -> None:
        key = (source.forge, source.host)
        for anchor in await asyncio.to_thread(self.store.list_branch_watches):
            if (anchor["forge"], anchor["host"]) != key or not valid_branch(anchor["branch"]):
                continue
            try:
                ref = await source.find_open_mr(anchor["repo"], anchor["branch"])
                if ref:
                    await asyncio.to_thread(self.store.promote_branch, anchor, ref)
            except Exception as exc:
                logger.warning("Forge branch: %s", safe_text(str(exc))[:140])

    async def _poll_source(self, source: ForgeSource) -> tuple[int, str]:
        me = await self.ensure_identity(source)
        await self._poll_branches(source)
        watermark = f"inbox_baseline:{source.forge}:{source.host}"
        baseline = await asyncio.to_thread(self.store.get_meta, watermark, None)
        seen = (baseline or "").split(",")
        inbox_error = ""
        try:
            entries = await source.fetch_inbox()
        except Exception as exc:
            # Missing notifications scope must not stop bound PR polling.
            entries, inbox_error = [], f"{type(exc).__name__}: {exc}"
        watches = {
            w["ref_key"]: w
            for w in await asyncio.to_thread(self.store.list_watches)
            if (w["forge"], w["host"]) == (source.forge, source.host)
        }
        fresh = []
        for entry in entries:
            if entry.inbox_id in seen:
                continue
            if (
                entry.action in _DIRECT
                and entry.author
                and entry.author.lower() in {me, *self.ignored_bots}
            ):
                continue
            if baseline is None:
                # Establish a quiet inbox baseline, but never swallow a direct
                # notification that arrived between binding and the first poll.
                watch = watches.get(entry.ref.key)
                if not watch or entry.action not in _DIRECT:
                    continue
                created, bound = parse_timestamp(entry.created_at), parse_timestamp(watch["created_at"])
                if created and bound and created < bound:
                    continue
            fresh.append(entry)
        forced = {e.ref.key for e in fresh if e.action in _DIRECT}
        inserted, complete_watches = [], set()

        async def poll_watch(watch, force):
            key = watch["ref_key"]
            try:
                events, complete = await self._poll_watch(source, watch, me, force)
            except Exception as exc:
                logger.warning("Forge watch: %s", safe_text(f"{key}: {exc}")[:200])
            else:
                inserted.extend(events)
                if complete:
                    complete_watches.add(key)

        for watch in watches.values():
            await poll_watch(watch, watch["ref_key"] in forced)
        if inbox_error:
            return len(inserted), inbox_error
        # Resolve only after polling: a new child or promoted branch may now own the entry.
        for key in forced - watches.keys():
            if watch := await asyncio.to_thread(self.store.find_watch, key):
                await poll_watch(watch, True)
        fallback = await self._inbox_fallback(fresh, inserted, me, complete_watches)
        inserted.extend(await asyncio.to_thread(self.store.enqueue_events, fallback))
        # Consume matched notifications too, otherwise the next poll emits a false fallback.
        current = [safe_text(e.inbox_id) for e in entries]
        ids = [i for i in seen if i and i not in current] + current
        new_baseline = ",".join(ids[-100:])
        if baseline != new_baseline:
            await asyncio.to_thread(self.store.set_meta, watermark, new_baseline)
        return len(inserted), ""

    async def _inbox_fallback(
        self, fresh: list[InboxEntry], inserted: list[ForgeEvent], me: str, complete_watches: set[str]
    ) -> list[ForgeEvent]:
        fallback = []
        for entry in fresh:
            watch = await asyncio.to_thread(self.store.find_watch, entry.ref.key, include_ignored=True)
            if watch:
                if watch["ignored"] or watch["intent"] == "dependency":
                    continue
                if entry.action not in _DIRECT | _ATTENTION:
                    continue
                # A thread can retain its review/mention reason after it closes.
                if stale_direct_notification(entry.ref.kind, entry.action, watch["last_state"],
                                             object_only=entry.object_only):
                    continue
                # Unlike mentions, genuine review requests can be opaque even on an open PR.
                if (entry.action in _MENTIONS and not entry.author and not entry.body
                        and entry.ref.key in complete_watches):
                    continue
                if watch["intent"] == "mention_only":
                    if entry.action not in _MENTIONS:
                        continue
                    if me and entry.body and not _mentions_user(entry.body, me):
                        continue
                if entry.action in _ATTENTION:
                    # Prefer the richer watch edge. An inbox-only CI failure
                    # still matters when the token cannot read the pipeline.
                    if entry.ref.kind != "mr" or watch["last_state"] in ("merged", "closed"):
                        continue
                    if entry.action == "build_failed" and watch["last_ci_status"] == "failed":
                        continue
                    if entry.action == "unmergeable":
                        if watch["last_unmergeable"]:
                            continue
                        if self.presence and watch["intent"] == "delegate":
                            peer = await self.presence.lookup(entry.ref)
                            if peer and peer.state in ("running", "queued"):
                                continue
                if any(self._matches(entry, ev) for ev in inserted):
                    continue
            body = safe_text(entry.body)
            excerpt_limit = 300 if watch else INBOX_EXCERPT_LIMIT
            fallback.append(
                ForgeEvent(
                    f"inbox:{entry.ref.forge}:{entry.ref.host}:{entry.inbox_id}",
                    watch["target_id"] if watch else "",
                    entry.ref,
                    "mr_attention" if entry.action in _ATTENTION else "inbox_item",
                    f"{_tag(entry.ref)} {_ACTION_LABELS.get(entry.action, '有新通知')}：{safe_text(entry.title)[:100]}",
                    {
                        "inbox_id": entry.inbox_id,
                        "self_assigned": bool(me and entry.author.lower() == me),
                        "title": safe_text(entry.title)[:200],
                        "source_branch": entry.source_branch,
                        "action": entry.action,
                        **({"object_only": True} if entry.object_only else {}),
                        "author": entry.author,
                        "excerpt": body[:excerpt_limit],
                        **({"excerpt_truncated": True} if not watch and len(body) > excerpt_limit else {}),
                        "url": entry.url or entry.ref.web_url,
                        "intent": (watch["intent"] or "mention_only") if watch else "",
                    },
                    entry.created_at,
                )
            )
        return fallback

    @staticmethod
    def _matches(entry: InboxEntry, event: ForgeEvent) -> bool:
        if (
            entry.action not in _DIRECT
            or event.kind != "comment_added"
            or event.ref.key != entry.ref.key
        ):
            return False
        payload = event.payload
        if entry.author and entry.author.lower() != payload["author"].lower():
            return False
        if "#note_" in entry.url:
            return entry.url.endswith(f"#note_{payload['note_id']}")
        if entry.body:
            return safe_text(entry.body)[:400] == payload["excerpt"]
        return bool(
            payload["mentioned"] or (entry.action == "review_requested" and payload["review_state"])
        )

    def _comment(self, watch, snap, note, me, intent) -> ForgeEvent | None:
        ref = snap.ref
        if note.system or (me and note.author.lower() == me):
            return None
        if not note.location and not note.review_state and note.author.lower() in self.ignored_bots:
            return None
        mentioned = _mentions_user(note.body, me)
        if intent == "mention_only" and not mentioned:
            return None
        if (
            intent == "delegate"
            and ref.kind == "mr"
            and not (me and snap.author.lower() == me)
            and not (note.location or mentioned)
        ):
            return None
        stream = (
            "review"
            if note.review_state
            else ("inline" if ref.forge == "github" and note.location else "note")
        )
        return ForgeEvent(
            f"{stream}:{ref.key}:{note.note_id}",
            watch["target_id"],
            ref,
            "comment_added",
            f"@{note.author} 批准了 {_tag(ref)}" if note.review_state == "APPROVED"
            else f"@{note.author} 要求修改 {_tag(ref)}" if note.review_state == "CHANGES_REQUESTED"
            else f"@{note.author} 回复了 {_tag(ref)}",
            {
                "note_id": note.note_id,
                "author": note.author,
                "location": note.location,
                "mentioned": mentioned,
                "review_state": note.review_state,
                **({"review_excerpt": _review_excerpt(note.body)} if note.review_state and note.body else {}),
                "excerpt": safe_text(note.body)[:400],
                "url": note.url or snap.web_url or ref.web_url,
            },
            note.created_at,
        )

    async def _poll_watch(self, source, watch, me, force_refresh) -> tuple[list[ForgeEvent], bool]:
        if (
            not force_refresh
            and watch["last_updated_at"]
            and watch["last_state"] in ("closed", "merged")
            and not watch.get("follow_mode")
            and not watch["target_id"].startswith(("personal:", "notify:"))
        ):
            return [], False
        key = watch["ref_key"]
        try:
            events = await self._check_item(source, watch, me, force_refresh)
        except Exception:
            self.failed_refs.add(key)
            raise
        self.checked_at[key] = datetime.now(UTC).isoformat()
        self.failed_refs.discard(key)
        return events

    async def _check_item(self, source, watch, me, force_refresh):
        ref = WorkRef.parse(watch["ref_key"])
        snap = await source.fetch_item(ref)
        intent = watch["intent"] or _infer(snap, me)
        last_notes_count = int(watch.get("last_notes_count", -1))
        notes_count_changed = (
            last_notes_count >= 0 and snap.user_notes_count != last_notes_count
        )
        unchanged = (
            watch["intent"]
            and snap.updated_at
            and snap.updated_at == watch["last_updated_at"]
            and not notes_count_changed
            and snap.head_sha == watch["last_head_sha"]
            and snap.pipeline_status == watch["last_ci_status"]
            and snap.pipeline_id == watch["last_pipeline_id"]
            and snap.state == watch["last_state"]
            and snap.unmergeable == bool(watch["last_unmergeable"])
        )
        # GitHub review submissions don't reliably advance the PR updated_at.
        notes, reviews_complete = (
            ([], True)
            if intent == "dependency"
            else await self._reviews(source, ref, watch["last_review_id"])
        )
        if unchanged and not force_refresh and not notes and reviews_complete:
            return [], False
        events, children = [], []
        complete = reviews_complete
        if intent != "dependency":
            if intent == "mention_only" and not me:
                # Cannot evaluate @self_username while identity probe is down; keep cursors untouched.
                complete = False
                notes = []
            else:
                try:
                    notes.extend(
                        await source.fetch_notes_since(
                            ref, watch["last_note_id"], after_review_note_id=watch["last_review_note_id"]
                        )
                    )
                except Exception as exc:
                    complete = False
                    logger.warning("Forge notes: %s", safe_text(str(exc))[:140])
                for note in notes:
                    if event := self._comment(watch, snap, note, me, intent):
                        events.append(event)
        if intent == "delegate" and ref.kind == "issue" and not watch.get("follow_mode"):
            try:
                related = await self._children(source, snap, watch, me)
            except Exception as exc:
                complete, related = False, []
                logger.warning("Forge related: %s", safe_text(str(exc))[:140])
            for mr in related:
                children.append((mr, _infer(mr, me)))
                events.append(
                    ForgeEvent(
                        f"mr_discovered:{mr.ref.key}",
                        watch["target_id"],
                        mr.ref,
                        "mr_discovered",
                        f"{_tag(ref)} 关联了 {_tag(mr.ref)}: {safe_text(mr.title)[:100]}",
                        {
                            "parent_ref": ref.key,
                            "sha": mr.head_sha,
                            "draft": mr.draft,
                            "url": mr.web_url or mr.ref.web_url,
                        },
                        mr.created_at,
                    )
                )
        edges = await self._edges(watch, snap, intent)
        if (self.ignore_paths and watch.get("follow_mode") == "analyze" and not events and not force_refresh
                and complete and edges and all(e.kind == "mr_updated" for e in edges)
                and any(e.event_key.startswith("new_commit:") for e in edges)
                and (compare := getattr(source, "compare_files", None))):
            rows = await compare(ref, watch["last_head_sha"], snap.head_sha)
            if _ignored_files(rows, self.ignore_paths):
                for event in edges:
                    if event.event_key.startswith("new_commit:"):
                        event.payload["reminder_only"] = True
        for event in edges:
            if not event.event_key.startswith("new_commit:"):
                continue
            author = ""
            if me and (fetch_author := getattr(source, "fetch_commit_author", None)):
                try:
                    async with asyncio.timeout(4):
                        author = (await fetch_author(ref, snap.head_sha)).strip()
                except Exception as exc:
                    logger.debug("Commit author unavailable: %s", type(exc).__name__)
            event.payload["self_commit"] = bool(me and (author or snap.author).lower() == me)
            event.payload["prev_sha"] = watch["last_head_sha"]
        events.extend(edges)
        for event in events:
            if ref.kind == "mr" and event.ref.key == ref.key:
                event.payload.update(head_sha=snap.head_sha, base_sha=snap.base_sha,
                                     head_repo=snap.head_repo, pr_author=snap.author)
        inserted = await asyncio.to_thread(
            self.store.advance_watch_and_enqueue,
            ref.key,
            snapshot=snap,
            intent=intent,
            target_id=watch["target_id"],
            notes_complete=complete,
            events=events,
            discovered_children=tuple(children),
            **{f"new_{k}": v for k, v in _cursors(notes, ref, watch).items()},
        )
        return inserted, complete and bool(me) and intent != "dependency"

    async def _edges(self, watch, snap, intent) -> list[ForgeEvent]:
        ref, sha = snap.ref, snap.head_sha
        events = []

        def add(prefix, kind, summary):
            events.append(
                ForgeEvent(
                    f"{prefix}:{ref.key}:{sha}" + (
                        f":{snap.pipeline_id}" if prefix in ("ci_fail", "ci_success", "mr_manual_ci") and snap.pipeline_id else ""
                    ),
                    watch["target_id"],
                    ref,
                    kind,
                    f"{_tag(ref)} {summary}",
                    {
                        "sha": sha,
                        "merge_commit_sha": snap.merge_commit_sha,
                        "pipeline_status": snap.pipeline_status,
                        "pipeline_id": snap.pipeline_id,
                        "url": snap.web_url or ref.web_url,
                    },
                    snap.updated_at,
                )
            )

        if intent == "mention_only":
            return []
        if snap.state == "merged" and watch["last_state"] != "merged":
            add("mr_merged", "mr_merged", f"已合入 {(snap.merge_commit_sha or sha)[:10]}")
        elif (snap.state == "closed" and watch["last_state"] != "closed"
              and (not watch.get("follow_mode") or intent != "dependency")):
            add("item_closed", "item_closed", "已关闭")
        elif intent != "dependency" and ref.kind == "mr" and snap.state == "opened":
            changed = (sha != watch["last_head_sha"] or snap.pipeline_status != watch["last_ci_status"]
                       or snap.pipeline_id != watch["last_pipeline_id"])
            if (changed and snap.pipeline_status == "manual" and not snap.draft
                    and intent == "delegate"):
                add("mr_manual_ci", "mr_updated", f"新提交 {sha[:10]} 待触发手动 CI")
            if watch.get("follow_mode") in ("continuous", "analyze") and sha and sha != watch["last_head_sha"]:
                add("new_commit", "mr_updated", f"新提交 {sha[:10]}")
            if changed and snap.pipeline_status == "failed":
                add("ci_fail", "mr_attention", f"流水线失败（{sha[:10]}）")
            if (changed and snap.pipeline_status == "success"
                    and (watch["last_ci_status"] != "success" or sha != watch["last_head_sha"])
                    and (watch.get("follow_mode") or watch["last_ci_status"] in ("running", "failed", "pending"))):
                add("ci_success", "mr_updated", f"自动检查已通过（{sha[:10]}）")
            if snap.unmergeable and not watch["last_unmergeable"]:
                peer = (
                    await self.presence.lookup(ref) if intent == "delegate" and self.presence else None
                )
                if not peer or peer.state not in ("running", "queued"):
                    add("mr_unmergeable", "mr_attention", "变为不可合并（冲突或需 rebase）")
        return events

    async def _poll_peer_holds(self) -> list[ForgeEvent]:
        if not self.presence:
            return []
        events = []
        for ref, status in await self.presence.list_holds():
            watch = await asyncio.to_thread(self.store.find_watch, ref.key)
            if not watch or watch["intent"] != "delegate" or (ref.forge, ref.host) not in self.sources:
                continue
            events.append(
                ForgeEvent(
                    f"peer_hold:{ref.key}:{status.updated_at or status.reason}",
                    watch["target_id"],
                    ref,
                    "peer_hold",
                    f"对方在 {_tag(ref)} 等待确认（{status.reason or '等待进一步反馈'}）",
                    {
                        "peer_state": status.state,
                        "reason": status.reason,
                        "step": status.step,
                        "url": ref.web_url,
                        "intent": watch["intent"],
                    },
                    status.updated_at,
                )
            )
        return await asyncio.to_thread(self.store.enqueue_events, events)

    async def _dispatch_pending(self, *, manual=False, immediate=None) -> list[str]:
        async with self._dispatch_lock:
            return await self._dispatch_batches(manual=manual, immediate=immediate)

    async def _dispatch_batches(self, *, manual=False, immediate=None) -> list[str]:
        await asyncio.to_thread(self.store.reconcile_inbox)
        pending = await asyncio.to_thread(
            self.store.pending_events,
            max_attempts=self.max_delivery_attempts,
            redeliver_after_sec=self.redeliver_after_sec,
        )
        by_target = defaultdict(list)
        for ev in pending:
            by_target[owner_key(ev["target_id"])].append(ev)
        unassigned = by_target.pop("", [])
        if self.on_unassigned and (
            unassigned or await asyncio.to_thread(self.store.get_meta, "inbox_cards", "{}") != "{}"
            or await asyncio.to_thread(self.store.get_meta, "inbox_analyzing", "[]") != "[]"
        ):
            try:
                await self.on_unassigned(unassigned, **({"manual": True} if manual else {}))
            except (ValueError, RuntimeError, OSError) as exc:
                # A failed card must not block delivery to other conversations.
                logger.warning("Git 通知暂时无法显示：%s", safe_text(str(exc))[:140])
        delivered = []
        for owner, batch in by_target.items():
            # Keep bursts inside the host event budget and the ack API's key limit.
            # The domain bus has a 64 KiB limit, including encoded keys.
            # Do not let one confirmed follow-up apply to a different assignment.
            # Leave other groups pending for the next delivery to this owner.
            scope = batch[0]["payload"].get("followup_id")
            batch = [ev for ev in batch if ev["payload"].get("followup_id") == scope]
            batch = batch[:50 if owner.startswith("thread:") else 12]
            target = batch[0]["target_id"]  # Keep legacy project ids on the wire.
            if not self.on_batch or await asyncio.to_thread(
                self.store.has_active_delivery,
                target,
                cooldown_sec=self.redeliver_after_sec,
            ):
                continue
            if target != immediate and await asyncio.to_thread(
                self.store.recently_woken,
                target,
                min_interval_sec=self.min_wakeup_interval_sec,
            ):
                continue
            peer_notes = {}
            if self.presence:
                for ref_key in {ev["ref_key"] for ev in batch}:
                    try:
                        ref = WorkRef.parse(ref_key)
                        if status := await self.presence.lookup(ref):
                            peer_notes[_tag(ref)] = status
                    except Exception as exc:
                        logger.warning("Forge presence: %s", safe_text(str(exc))[:140])
            seen = await asyncio.to_thread(self.store.woke_intents, target)
            if await asyncio.to_thread(self.store.has_meta, f"archived:{owner}"):
                continue
            while batch:
                message = format_leader_batch(target, batch, peer_notes, seen)
                keys = [e["event_key"] for e in batch]
                try:
                    result = await self.on_batch(target, batch, message)
                except BatchTooLarge:
                    if len(batch) == 1:
                        # An unrepresentable key cannot be truncated. Bound retries like other failures.
                        await asyncio.to_thread(self.store.mark_delivered, keys, target_id=target)
                        await asyncio.to_thread(self.store.mark_retryable, keys)
                        break
                    batch = batch[:len(batch)//2]
                    continue
                if result:
                    if result is True:  # Domain events already reserved their attempt before publishing.
                        await asyncio.to_thread(self.store.mark_delivered, keys, target_id=target)
                    delivered.append(target)
                break
        return delivered
