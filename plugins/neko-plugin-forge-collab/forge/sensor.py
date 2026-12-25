"""Zero-LLM incremental Forge sensor with anti-ping-pong and coalesced Leader wakeups."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from neko_plugin_sdk import redact_secrets

from .store import ForgeStore
from .types import (
    ForgeEvent,
    ForgeSource,
    ItemSnapshot,
    PeerPresence,
    PeerStatus,
    WorkRef,
)

logger = logging.getLogger(__name__)

_TITLE_ISSUE_RE = re.compile(r"#(\d+)")


def _title_targets_other_issue(title: str, parent_issue_iid: int) -> bool:
    """Filter out unrelated MRs that merely mention this issue in body while targeting another issue in title."""
    nums = {int(m) for m in _TITLE_ISSUE_RE.findall(title or "")}
    return bool(nums) and parent_issue_iid not in nums


def _author_allowed_for_issue(
    mr_author: str, issue_assignees: tuple[str, ...], self_username: str
) -> bool:
    """When an issue has explicit assignees, only auto-discover MRs authored by those assignees or self."""
    if not issue_assignees or not mr_author:
        return True
    allowed = {a.lower() for a in issue_assignees}
    if self_username:
        allowed.add(self_username.lower())
    return mr_author.lower() in allowed


def _mentions_user(body: str, username: str) -> bool:
    if not username or not body:
        return False
    return bool(re.search(rf"(?i)(?<![a-z0-9_])@{re.escape(username)}(?![a-z0-9_])", body))


def _parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


_KIND_LABELS = {
    "comment_added": "新评论",
    "mr_discovered": "新 MR",
    "mr_updated": "待触发 CI",
    "mr_attention": "需关注",
    "mr_merged": "已合入",
    "peer_hold": "对方等待",
    "inbox_item": "新通知",
}


def _clean_first_sentence(text: str, limit: int = 84) -> str:
    """Extract a clean single-line excerpt with no broken markdown/backticks."""
    if not text:
        return ""
    flat = " ".join(line.strip().lstrip("#>*- ") for line in text.splitlines() if line.strip())
    # Strip markdown links [label](url) -> label and code fences.
    flat = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", flat)
    flat = flat.replace("`", "").replace("**", "")
    flat = re.sub(r"\s+", " ", flat).strip()
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip(" ,.;:，。；：") + "…"


def format_leader_batch(
    target_id: str,
    events: list[dict[str, Any]],
    peer_notes: dict[str, PeerStatus] | None = None,
) -> str:
    tags: list[str] = []
    rows: list[str] = []
    for ev in events:
        payload = ev.get("payload") or {}
        url = str(payload.get("url") or "").strip()
        loc = payload.get("location")
        kind = str(ev.get("kind") or "")
        kind_cn = _KIND_LABELS.get(kind, "动态")
        try:
            ref = WorkRef.parse(str(ev.get("ref_key") or ""))
            short_repo = ref.repo.rsplit("/", 1)[-1]
            tag = f"{short_repo}{'!' if ref.kind == 'mr' else '#'}{ref.iid}"
        except ValueError:
            tag = ""
        if tag and tag not in tags:
            tags.append(tag)

        if kind == "comment_added":
            author = str(payload.get("author") or "").strip()
            excerpt = _clean_first_sentence(str(payload.get("excerpt") or ""))
            head = f"@{author} 评论 {tag}" if author else f"{tag} 新评论"
            if loc:
                head += f" ({loc})"
            text = f"{head}：{excerpt}" if excerpt else head
        elif kind == "mr_updated":
            sha = str(payload.get("sha") or "")[:8]
            text = f"{tag} 新提交 {sha}" if sha else f"{tag} 待触发 CI"
        elif kind == "mr_merged":
            sha = str(payload.get("merge_commit_sha") or payload.get("sha") or "")[:8]
            text = f"{tag} 已合入 {sha}".strip()
        else:
            summary = str(ev.get("summary") or "").strip()
            if tag and ref.repo in summary:  # type: ignore[possibly-undefined]
                summary = summary.replace(ref.repo, short_repo)  # type: ignore[possibly-undefined]
            text = summary or tag

        label = f"[{kind_cn}]({url})" if url else f"[{kind_cn}]"
        rows.append(f"- {label} {text}")

    scope = " / ".join(tags[:3]) + (" 等" if len(tags) > 3 else "")
    header = f"[Git 更新] {scope}（{len(events)} 条）" if scope else f"[Git 更新] {len(events)} 条"
    lines = [header, *rows]
    if peer_notes:
        summary = "; ".join(f"{k}: {v.compact()}" for k, v in peer_notes.items())
        lines.append(f"旁路：{summary}")
    return "\n".join(lines)


class ForgeSensor:
    def __init__(
        self,
        store: ForgeStore,
        source: ForgeSource,
        *,
        self_username: str = "",
        presence: PeerPresence | None = None,
        max_delivery_attempts: int = 2,
        redeliver_after_sec: int = 600,
        min_wakeup_interval_sec: int = 300,
        on_batch: Callable[[str, list[dict[str, Any]], str], Awaitable[bool]] | None = None,
        on_unassigned: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
        on_exhausted: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
    ):
        self.store = store
        self.source = source
        self.self_username = self_username.strip().lower()
        self.presence = presence
        self.max_delivery_attempts = max_delivery_attempts
        self.redeliver_after_sec = redeliver_after_sec
        self.min_wakeup_interval_sec = max(0, int(min_wakeup_interval_sec))
        self.on_batch = on_batch
        self.on_unassigned = on_unassigned
        self.on_exhausted = on_exhausted
        self._in_flight: set[str] = set()
        self.last_error: str = ""
        self.consecutive_errors: int = 0

    async def ensure_identity(self) -> str:
        if self.self_username:
            return self.self_username
        cached = self.store.get_meta(f"identity:{self.source.forge}:{self.source.host}")
        if cached:
            self.self_username = cached.lower()
            return self.self_username
        try:
            user = (await self.source.probe_identity()).strip().lower()
        except Exception:
            return ""
        if user:
            self.self_username = user
            self.store.set_meta(f"identity:{self.source.forge}:{self.source.host}", user)
        return self.self_username

    async def bind(
        self,
        target_id: str,
        ref: WorkRef,
        *,
        establish_baseline: bool = True,
    ) -> dict[str, Any]:
        """Bind a WorkRef to a target session. Cold-start baseline prevents historical floods."""
        snapshot: ItemSnapshot | None = None
        last_note_id = 0
        last_review_note_id = 0
        if establish_baseline:
            snapshot = await self.source.fetch_item(ref)
            notes = await self.source.fetch_notes_since(ref, 0, after_review_note_id=0)
            for n in notes:
                if self.source.forge == "github" and n.location:
                    last_review_note_id = max(last_review_note_id, n.note_id)
                else:
                    last_note_id = max(last_note_id, n.note_id)
        row = await asyncio.to_thread(
            self.store.upsert_watch,
            ref,
            target_id,
            snapshot=snapshot,
            last_note_id=last_note_id,
            last_review_note_id=last_review_note_id,
        )
        if establish_baseline and ref.kind == "issue" and snapshot is not None:
            await self._seed_related_mrs(target_id, ref, snapshot)
        return row

    async def _seed_related_mrs(
        self, target_id: str, issue_ref: WorkRef, issue_snap: ItemSnapshot
    ) -> None:
        related = await self.source.fetch_related_mrs(issue_ref)
        issue_created = _parse_iso(issue_snap.created_at)
        for mr in related:
            if mr.ref.repo != issue_ref.repo:
                continue
            mr_created = _parse_iso(mr.created_at)
            if issue_created and mr_created and mr_created < issue_created:
                continue
            if _title_targets_other_issue(mr.title, issue_ref.iid):
                continue
            if not _author_allowed_for_issue(mr.author, issue_snap.assignees, self.self_username):
                continue
            if await asyncio.to_thread(
                self.store.find_watch, mr.ref.key, include_ignored=True
            ):
                continue
            mr_notes = await self.source.fetch_notes_since(mr.ref, 0)
            last_nid = max((n.note_id for n in mr_notes), default=0)
            await asyncio.to_thread(
                self.store.upsert_watch,
                mr.ref,
                target_id,
                snapshot=mr,
                last_note_id=last_nid,
                parent_ref_key=issue_ref.key,
                auto_discovered=True,
            )

    async def poll_once(self) -> dict[str, Any]:
        """Run one bounded O(1)-pruned sensing pass and dispatch coalesced batches."""
        await self.ensure_identity()
        new_events: list[ForgeEvent] = []
        try:
            new_events.extend(await self._poll_inbox())
            new_events.extend(await self._poll_watches())
            new_events.extend(await self._poll_peer_holds())
            self.last_error = ""
            self.consecutive_errors = 0
        except Exception as exc:
            self.last_error = redact_secrets(f"{type(exc).__name__}: {str(exc)[:180]}")
            self.consecutive_errors += 1
            logger.warning("Forge poll failed: %s", self.last_error)
            return {
                "ok": False,
                "error": self.last_error,
                "new_events": 0,
                "delivered_targets": [],
            }

        delivered_targets = await self._dispatch_pending()
        exhausted = await asyncio.to_thread(
            self.store.exhausted_events, max_attempts=self.max_delivery_attempts
        )
        if exhausted and self.on_exhausted:
            await self.on_exhausted(exhausted)
        return {
            "ok": True,
            "new_events": len(new_events),
            "delivered_targets": delivered_targets,
            "counts": await asyncio.to_thread(self.store.counts),
        }

    async def _poll_inbox(self) -> list[ForgeEvent]:
        entries = await self.source.fetch_inbox()
        watermark_key = f"inbox_baseline:{self.source.forge}:{self.source.host}"
        if not await asyncio.to_thread(self.store.has_meta, watermark_key):
            # Cold-start: record existing inbox IDs as already seen so we do not flood.
            # Even an empty inbox establishes the baseline so subsequent items are delivered.
            seen_ids = sorted({e.inbox_id for e in entries})
            await asyncio.to_thread(self.store.set_meta, watermark_key, ",".join(seen_ids[-100:]))
            return []
        baseline_set = await asyncio.to_thread(self.store.get_meta, watermark_key)
        baseline_ids = set(baseline_set.split(",")) if baseline_set else set()
        candidates: list[ForgeEvent] = []
        for entry in entries:
            if entry.inbox_id in baseline_ids:
                continue
            if entry.author and entry.author.lower() == self.self_username and entry.action in (
                "mentioned",
                "directly_addressed",
            ):
                continue
            watch = await asyncio.to_thread(self.store.find_watch, entry.ref.key)
            target_id = watch["target_id"] if watch else ""
            if watch and entry.action in ("mentioned", "directly_addressed"):
                # Bound items already ingest full discussions in _poll_watches; avoid duplicate comment noise.
                continue
            candidates.append(
                ForgeEvent(
                    event_key=f"inbox:{self.source.forge}:{self.source.host}:{entry.inbox_id}",
                    target_id=target_id,
                    ref=entry.ref,
                    kind="mr_attention" if entry.action in ("unmergeable", "build_failed") else "inbox_item",
                    summary=f"{entry.action} on {entry.ref.repo}{'!' if entry.ref.kind == 'mr' else '#'}{entry.ref.iid}: {entry.title[:100]}",
                    payload={
                        "inbox_id": entry.inbox_id,
                        "action": entry.action,
                        "author": entry.author,
                        "excerpt": entry.body[:300],
                        "url": entry.url or entry.ref.web_url,
                    },
                    created_at=entry.created_at,
                )
            )
        return await asyncio.to_thread(self.store.enqueue_events, candidates)

    async def _poll_watches(self) -> list[ForgeEvent]:
        watches = await asyncio.to_thread(self.store.list_watches)
        all_inserted: list[ForgeEvent] = []
        for watch in watches:
            if watch["forge"] != self.source.forge or watch["host"] != self.source.host:
                continue
            if watch["last_state"] in ("closed", "merged"):
                continue
            ref = WorkRef(
                watch["forge"], watch["host"], watch["repo"], watch["kind"], int(watch["iid"])
            )
            try:
                snap = await self.source.fetch_item(ref)
            except Exception as exc:
                # Isolate single-watch 403/404/transient errors so other watches keep progressing.
                logger.warning(
                    "Skipping watch %s due to fetch error: %s",
                    ref.key,
                    redact_secrets(f"{type(exc).__name__}: {str(exc)[:140]}"),
                )
                continue
            # Two-tier pruning: skip heavy note/MR fetches if updated_at and key fields are unchanged.
            unchanged = (
                snap.updated_at
                and snap.updated_at == watch["last_updated_at"]
                and snap.head_sha == watch["last_head_sha"]
                and snap.pipeline_status == watch["last_ci_status"]
                and snap.state == watch["last_state"]
                and int(snap.unmergeable) == int(watch["last_unmergeable"])
            )
            if unchanged:
                continue
            events: list[ForgeEvent] = []
            new_last_note_id = int(watch["last_note_id"])
            new_last_review_note_id = int(watch.get("last_review_note_id") or 0)

            # 1) Fetch incremental notes/discussions (captures non-@ replies & inline reviews).
            try:
                notes = await self.source.fetch_notes_since(
                    ref, new_last_note_id, after_review_note_id=new_last_review_note_id
                )
            except Exception as exc:
                logger.warning(
                    "Skipping notes for %s: %s",
                    ref.key,
                    redact_secrets(f"{type(exc).__name__}: {str(exc)[:140]}"),
                )
                notes = []
            for note in notes:
                if self.source.forge == "github" and note.location:
                    new_last_review_note_id = max(new_last_review_note_id, note.note_id)
                else:
                    new_last_note_id = max(new_last_note_id, note.note_id)
                if note.system:
                    continue
                if self.self_username and note.author.lower() == self.self_username:
                    continue  # Anti-ping-pong: ignore self-authored comments.
                # Actionable-only filter on MRs: allow inline diff reviews even without @mention,
                # while filtering general third-party cross-talk that does not @mention self.
                if (
                    ref.kind == "mr"
                    and self.self_username
                    and not note.location
                    and not _mentions_user(note.body, self.self_username)
                ):
                    continue
                events.append(
                    ForgeEvent(
                        event_key=f"note:{ref.key}:{note.note_id}",
                        target_id=watch["target_id"],
                        ref=ref,
                        kind="comment_added",
                        summary=f"@{note.author} 回复了 {ref.repo}{'!' if ref.kind == 'mr' else '#'}{ref.iid}",
                        payload={
                            "note_id": note.note_id,
                            "author": note.author,
                            "location": note.location,
                            "excerpt": note.body[:400],
                            "url": note.url or snap.web_url or ref.web_url,
                        },
                        created_at=note.created_at,
                    )
                )

            # 2) Auto-discover newly split child MRs for watched Issues (same repo, created after issue).
            discovered_children: list[tuple[WorkRef, str, ItemSnapshot, int]] = []
            if ref.kind == "issue":
                issue_created = _parse_iso(watch["item_created_at"] or snap.created_at)
                stored_assignees = tuple(
                    json.loads(watch.get("assignees_json") or "[]")
                )
                issue_assignees = snap.assignees or stored_assignees
                related = await self.source.fetch_related_mrs(ref)
                for mr in related:
                    if mr.ref.repo != ref.repo:
                        continue
                    mr_created = _parse_iso(mr.created_at)
                    if issue_created and mr_created and mr_created < issue_created:
                        continue
                    if _title_targets_other_issue(mr.title, ref.iid):
                        continue
                    if not _author_allowed_for_issue(mr.author, issue_assignees, self.self_username):
                        continue
                    existing_child = await asyncio.to_thread(
                        self.store.find_watch, mr.ref.key, include_ignored=True
                    )
                    if existing_child:
                        continue
                    discovered_children.append((mr.ref, watch["target_id"], mr, 0))
                    events.append(
                        ForgeEvent(
                            event_key=f"mr_discovered:{mr.ref.key}",
                            target_id=watch["target_id"],
                            ref=mr.ref,
                            kind="mr_discovered",
                            summary=f"{ref.repo}#{ref.iid} 产出新 MR !{mr.ref.iid}: {mr.title[:100]}",
                            payload={
                                "parent_ref": ref.key,
                                "sha": mr.head_sha,
                                "draft": mr.draft,
                                "url": mr.web_url or mr.ref.web_url,
                            },
                            created_at=mr.created_at,
                        )
                    )

            # 3) MR edge transitions (merged, new head_sha, unmergeable, CI failed/passed).
            if ref.kind == "mr":
                if snap.state == "merged" and watch["last_state"] != "merged":
                    events.append(
                        ForgeEvent(
                            event_key=f"mr_merged:{ref.key}:{snap.merge_commit_sha or snap.head_sha}",
                            target_id=watch["target_id"],
                            ref=ref,
                            kind="mr_merged",
                            summary=f"{ref.repo}!{ref.iid} 已合入（SHA {(snap.merge_commit_sha or snap.head_sha)[:10]}）",
                            payload={
                                "sha": snap.head_sha,
                                "merge_commit_sha": snap.merge_commit_sha,
                                "url": snap.web_url or ref.web_url,
                            },
                            created_at=snap.updated_at,
                        )
                    )
                elif snap.state == "opened":
                    # Actionable-only: skip bare push wakeups unless CI is waiting on manual trigger.
                    if (
                        snap.head_sha
                        and snap.head_sha != watch["last_head_sha"]
                        and not snap.draft
                        and snap.pipeline_status == "manual"
                    ):
                        events.append(
                            ForgeEvent(
                                event_key=f"mr_manual_ci:{ref.key}:{snap.head_sha}",
                                target_id=watch["target_id"],
                                ref=ref,
                                kind="mr_updated",
                                summary=f"{ref.repo}!{ref.iid} 新提交 `{snap.head_sha[:10]}` 待触发手动 CI",
                                payload={
                                    "sha": snap.head_sha,
                                    "pipeline_status": snap.pipeline_status,
                                    "url": snap.web_url or ref.web_url,
                                },
                                created_at=snap.updated_at,
                            )
                        )
                    if snap.unmergeable and not watch["last_unmergeable"]:
                        # Suppress noisy nudges if sidecar PeerPresence shows peer is already fixing it.
                        peer = await self.presence.lookup(ref) if self.presence else None
                        if not (peer and peer.state in ("running", "queued")):
                            events.append(
                                ForgeEvent(
                                    event_key=f"mr_unmergeable:{ref.key}:{snap.head_sha}",
                                    target_id=watch["target_id"],
                                    ref=ref,
                                    kind="mr_attention",
                                    summary=f"{ref.repo}!{ref.iid} 变为不可合并（冲突或需 rebase）",
                                    payload={
                                        "sha": snap.head_sha,
                                        "url": snap.web_url or ref.web_url,
                                    },
                                    created_at=snap.updated_at,
                                )
                            )
                    if snap.pipeline_status == "failed" and watch["last_ci_status"] != "failed":
                        events.append(
                            ForgeEvent(
                                event_key=f"ci_fail:{ref.key}:{snap.head_sha}",
                                target_id=watch["target_id"],
                                ref=ref,
                                kind="mr_attention",
                                summary=f"{ref.repo}!{ref.iid} 流水线失败（`{snap.head_sha[:10]}`）",
                                payload={
                                    "sha": snap.head_sha,
                                    "pipeline_status": "failed",
                                    "url": snap.web_url or ref.web_url,
                                },
                                created_at=snap.updated_at,
                            )
                        )

            inserted = await asyncio.to_thread(
                self.store.advance_watch_and_enqueue,
                watch["ref_key"],
                snapshot=snap,
                new_last_note_id=new_last_note_id,
                new_last_review_note_id=new_last_review_note_id,
                events=events,
                discovered_children=discovered_children,
            )
            all_inserted.extend(inserted)
        return all_inserted

    async def _poll_peer_holds(self) -> list[ForgeEvent]:
        """Sidecar silent-hold catcher: emits peer_hold only for watched refs stuck in hold."""
        if not self.presence:
            return []
        holds = await self.presence.list_holds()
        candidates: list[ForgeEvent] = []
        for ref, status in holds:
            watch = await asyncio.to_thread(self.store.find_watch, ref.key)
            if not watch:
                continue
            candidates.append(
                ForgeEvent(
                    event_key=f"peer_hold:{ref.key}:{status.updated_at or status.reason}",
                    target_id=watch["target_id"],
                    ref=ref,
                    kind="peer_hold",
                    summary=f"对方执行器在 {ref.repo}{'!' if ref.kind == 'mr' else '#'}{ref.iid} 处于 hold（{status.reason or '等待确认'}）",
                    payload={
                        "peer_state": status.state,
                        "reason": status.reason,
                        "step": status.step,
                        "url": ref.web_url,
                    },
                    created_at=status.updated_at,
                )
            )
        return await asyncio.to_thread(self.store.enqueue_events, candidates)

    async def _dispatch_pending(self) -> list[str]:
        pending = await asyncio.to_thread(
            self.store.pending_events,
            max_attempts=self.max_delivery_attempts,
            redeliver_after_sec=self.redeliver_after_sec,
        )
        if not pending:
            return []
        by_target: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for ev in pending:
            by_target[ev["target_id"]].append(ev)

        delivered_targets: list[str] = []
        unassigned = by_target.pop("", [])
        if unassigned and self.on_unassigned:
            fresh_unassigned = [e for e in unassigned if int(e.get("attempts") or 0) == 0]
            if fresh_unassigned:
                await self.on_unassigned(fresh_unassigned)
                await asyncio.to_thread(
                    self.store.mark_delivered, [e["event_key"] for e in fresh_unassigned]
                )

        for target_id, batch in by_target.items():
            if target_id in self._in_flight:
                continue  # Single-flight per target: coalesce while active.
            if await asyncio.to_thread(
                self.store.has_active_delivery,
                target_id,
                cooldown_sec=self.redeliver_after_sec,
            ):
                continue  # Wait for current downstream Leader turn to settle before sending next batch.
            if await asyncio.to_thread(
                self.store.recently_woken,
                target_id,
                min_interval_sec=self.min_wakeup_interval_sec,
            ):
                continue  # Project debounce window: coalesce bursts instead of waking every poll.
            peer_notes: dict[str, PeerStatus] = {}
            if self.presence:
                for ev in batch:
                    try:
                        ref = WorkRef.parse(ev["ref_key"])
                    except ValueError:
                        continue
                    st = await self.presence.lookup(ref)
                    if st:
                        peer_notes[f"{ref.repo.rsplit('/', 1)[-1]}{'!' if ref.kind == 'mr' else '#'}{ref.iid}"] = st
            message = format_leader_batch(target_id, batch, peer_notes or None)
            if self.on_batch:
                self._in_flight.add(target_id)
                try:
                    ok = await self.on_batch(target_id, batch, message)
                finally:
                    self._in_flight.discard(target_id)
                if ok:
                    await asyncio.to_thread(
                        self.store.mark_delivered, [e["event_key"] for e in batch]
                    )
                    delivered_targets.append(target_id)
        return delivered_targets
