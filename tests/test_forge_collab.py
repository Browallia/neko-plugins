"""Contract and behavior tests for neko-plugin-forge-collab (SDK 1.5 + ctx.http)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from conftest import DEV_PROJECTS, REPO, enable, new_host
from fastapi import FastAPI
from fastapi.testclient import TestClient

FORGE = "neko-plugin-forge-collab"
PLUGIN_ROOT = REPO / "plugins" / FORGE
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from forge.inbox import item_key  # noqa: E402
from forge.sensor import DEFAULT_BOTS, ForgeSensor  # noqa: E402
from forge.sources import (  # noqa: E402
    AiOrgPresence,
    GitHubSource,
    GitLabSource,
    _diff_tier,
    _evidence_size,
)
from forge.store import ForgeStore  # noqa: E402
from forge.types import (  # noqa: E402
    ForgeEvent,
    InboxEntry,
    ItemSnapshot,
    NoteItem,
    PeerStatus,
    WorkRef,
)

from neko_plugin_sdk import PluginHttpError  # noqa: E402


class FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self) -> Any:
        return self._payload


class FakeHttpPort:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        return self._handler(url, kwargs)


class FakeSource:
    forge = "gitlab"
    host = "gitlab.example.com"

    def __init__(self):
        self.identity = "alice"
        self.inbox: list[InboxEntry] = []
        self.items: dict[str, ItemSnapshot] = {}
        self.notes: dict[str, list[NoteItem]] = {}
        self.related: dict[str, list[ItemSnapshot]] = {}
        self.fail_items: set[str] = set()
        self.note_fetches = 0

    async def probe_identity(self) -> str:
        return self.identity

    async def fetch_inbox(self) -> list[InboxEntry]:
        return list(self.inbox)

    async def fetch_item(self, ref: WorkRef) -> ItemSnapshot:
        if ref.key in self.fail_items:
            raise RuntimeError("HTTP 403 Forbidden with token=sk-1234567890abcdefghijklmnop")
        return self.items[ref.key]

    async def fetch_notes_since(
        self, ref: WorkRef, after_note_id: int, *, after_review_note_id: int = 0
    ) -> list[NoteItem]:
        self.note_fetches += 1
        out = []
        for n in self.notes.get(ref.key, []):
            cursor = after_review_note_id if (self.forge == "github" and n.location) else after_note_id
            if n.note_id > cursor:
                out.append(n)
        return out

    async def fetch_related_mrs(self, ref: WorkRef) -> list[ItemSnapshot]:
        return list(self.related.get(ref.key, []))

    async def fetch_reviews_since(self, ref, after_review_id):
        return []

    async def aclose(self) -> None:
        return None


class FakePresence:
    def __init__(self):
        self.statuses: dict[str, PeerStatus] = {}
        self.holds: list[tuple[WorkRef, PeerStatus]] = []

    async def lookup(self, ref: WorkRef) -> PeerStatus | None:
        return self.statuses.get(ref.key)

    async def list_holds(self) -> list[tuple[WorkRef, PeerStatus]]:
        return list(self.holds)

    async def aclose(self) -> None:
        return None


def test_workref_parse_gitlab_and_github():
    gl_issue = WorkRef.parse("https://gitlab.example.com/acme/core/service/-/issues/39")
    assert gl_issue == WorkRef("gitlab", "gitlab.example.com", "acme/core/service", "issue", 39)
    gl_mr = WorkRef.parse("http://gitlab.example.com/acme/repo/-/merge_requests/345")
    assert gl_mr.kind == "mr" and gl_mr.iid == 345
    gh_pr = WorkRef.parse("https://github.com/acme/repo/pull/12")
    assert gh_pr == WorkRef("github", "github.com", "acme/repo", "mr", 12)
    assert WorkRef.parse(gh_pr.key) == gh_pr


@pytest.mark.anyio
async def test_cold_start_empty_inbox_baseline_and_per_watch_isolation(tmp_path: Path):
    store = ForgeStore(tmp_path / "forge.sqlite3")
    src = FakeSource()
    broken_issue = WorkRef("gitlab", src.host, "acme/private", "issue", 1)
    good_issue = WorkRef("gitlab", src.host, "acme/public", "issue", 2)
    src.items[broken_issue.key] = ItemSnapshot(
        ref=broken_issue, title="Private", state="opened", updated_at="2026-01-01T00:00:00Z"
    )
    src.items[good_issue.key] = ItemSnapshot(
        ref=good_issue, title="Public", state="opened", updated_at="2026-01-01T00:00:00Z"
    )
    delivered: list[list[dict]] = []
    unassigned_seen: list[list[dict]] = []

    async def on_batch(target_id, events, message):
        delivered.append(events)
        return True

    async def on_unassigned(events):
        unassigned_seen.append(events)

    sensor = ForgeSensor(
        store,
        src,
        self_username="alice",
        min_wakeup_interval_sec=0,
        on_batch=on_batch,
        on_unassigned=on_unassigned,
    )
    await sensor.bind("proj-1", broken_issue, establish_baseline=True)
    await sensor.bind("proj-1", good_issue, establish_baseline=True)

    # First poll with EMPTY inbox must still establish baseline.
    assert (await sensor.poll_once())["new_events"] == 0
    assert store.has_meta("inbox_baseline:gitlab:gitlab.example.com") is True

    # Now broken_issue starts returning 403, while good_issue gets a new comment and inbox gets a new todo.
    src.fail_items.add(broken_issue.key)
    src.items[good_issue.key] = ItemSnapshot(
        ref=good_issue, title="Public", state="opened", updated_at="2026-01-01T01:00:00Z"
    )
    src.notes[good_issue.key] = [NoteItem(10, "bob", "Ready for review", "2026-01-01T01:00:00Z")]
    src.inbox = [
        InboxEntry(
            inbox_id="5001",
            action="mentioned",
            ref=WorkRef("gitlab", src.host, "acme/other", "issue", 9),
            author="carol",
            title="Other issue",
            body="@alice please check",
            created_at="2026-01-01T01:00:00Z",
        )
    ]
    res = await sensor.poll_once()
    assert res["ok"] is True
    assert len(delivered) == 1
    assert len(unassigned_seen) == 1


@pytest.mark.anyio
async def test_github_separate_inline_review_cursor_and_non_mention_inline_delivery(tmp_path: Path):
    store = ForgeStore(tmp_path / "forge.sqlite3")
    pr = WorkRef("github", "github.com", "acme/app", "mr", 42)

    def handler(url: str, kwargs: dict[str, Any]):
        if url.endswith("/repos/acme/app/pulls/42"):
            return FakeResponse(
                200,
                {
                    "title": "Demo PR",
                    "state": "open",
                    "updated_at": state["updated_at"],
                    "created_at": "2026-01-01T00:00:00Z",
                    "user": {"login": "bob"},
                    "head": {"sha": "abc12345"},
                },
            )
        if url.endswith("/repos/acme/app/issues/42/comments"):
            return FakeResponse(200, state["issue_comments"])
        if url.endswith("/repos/acme/app/pulls/42/comments"):
            return FakeResponse(200, state["review_comments"])
        if url.endswith("/notifications"):
            return FakeResponse(200, [])
        return FakeResponse(404, {})

    state: dict[str, Any] = {
        "updated_at": "2026-01-01T00:00:00Z",
        "issue_comments": [{"id": 9000, "user": {"login": "bob"}, "body": "initial", "created_at": "2026-01-01T00:00:00Z"}],
        "review_comments": [{"id": 100, "user": {"login": "bob"}, "body": "old inline", "path": "src/a.py", "line": 10, "created_at": "2026-01-01T00:00:00Z"}],
    }
    http = FakeHttpPort(handler)
    gh = GitHubSource("https://api.github.com", "tok", http=http)
    batches: list[list[dict]] = []

    async def on_batch(target_id, events, message):
        batches.append(events)
        return True

    sensor = ForgeSensor(store, gh, self_username="alice", min_wakeup_interval_sec=0, on_batch=on_batch)
    await sensor.bind("proj-gh", pr, establish_baseline=True)

    # New inline review comment has ID 101 (< issue comment ID 9000) and NO @alice mention.
    state["updated_at"] = "2026-01-01T01:00:00Z"
    state["review_comments"].append(
        {
            "id": 101,
            "user": {"login": "carol"},
            "body": "Please guard null input here.",
            "path": "src/a.py",
            "line": 22,
            "created_at": "2026-01-01T01:00:00Z",
        }
    )
    res = await sensor.poll_once()
    assert res["ok"] is True and res["new_events"] == 1
    assert len(batches) == 1
    assert batches[0][0]["payload"]["location"] == "src/a.py:22"


@pytest.mark.anyio
async def test_retry_clears_delivered_at_so_cooldown_does_not_block(tmp_path: Path):
    store = ForgeStore(tmp_path / "forge.sqlite3")
    src = FakeSource()
    mr = WorkRef("gitlab", src.host, "acme/api", "mr", 77)
    src.items[mr.key] = ItemSnapshot(
        ref=mr, title="Fix", state="opened", updated_at="2026-01-01T00:00:00Z", head_sha="s1"
    )
    deliveries: list[list[dict]] = []

    async def on_batch(target_id, events, message):
        deliveries.append(events)
        return True

    sensor = ForgeSensor(
        store,
        src,
        self_username="alice",
        max_delivery_attempts=2,
        redeliver_after_sec=600,
        min_wakeup_interval_sec=300,
        on_batch=on_batch,
    )
    await sensor.bind("proj-1", mr, establish_baseline=True)

    src.items[mr.key] = ItemSnapshot(
        ref=mr, title="Fix", state="opened", updated_at="2026-01-01T01:00:00Z", head_sha="s2", pipeline_status="manual"
    )
    await sensor.poll_once()
    assert len(deliveries) == 1
    keys = [e["event_key"] for e in deliveries[0]]

    # Simulate downstream turn failure -> mark_retryable clears delivered_at -> immediate retry succeeds.
    store.mark_retryable(keys)
    await sensor.poll_once()
    assert len(deliveries) == 2
    assert store.exhausted_events() == []  # the second attempt is awaiting a receipt
    assert {e["event_key"] for e in store.exhausted_events(redeliver_after_sec=0)} == set(keys)
    store.mark_retryable(keys)
    assert {e["event_key"] for e in store.exhausted_events()} == set(keys)
    await sensor.poll_once()
    assert len(deliveries) == 2


@pytest.mark.anyio
async def test_gitlab_etag_and_ai_org_presence_https_header_auth_and_401_cache_clear():
    def gl_handler(url: str, kwargs: dict[str, Any]):
        if url.endswith("/api/v4/user"):
            if (kwargs.get("headers") or {}).get("If-None-Match") == '"u1"':
                return FakeResponse(304)
            return FakeResponse(200, {"username": "alice"}, headers={"ETag": '"u1"'})
        return FakeResponse(500)

    gl_http = FakeHttpPort(gl_handler)
    gl = GitLabSource("https://gitlab.example.com", "tok", http=gl_http)
    assert await gl.probe_identity() == "alice"
    assert await gl.probe_identity() == "alice"
    assert len(gl_http.calls) == 2

    # AiOrgPresence must reject non-HTTPS URLs.
    with pytest.raises(ValueError, match="https://"):
        AiOrgPresence("http://board.example.com/tasks", "secret", http=gl_http)

    # Uses Authorization Bearer header, disables redirects, and clears cache on 401.
    ref = WorkRef("gitlab", "gitlab.example.com", "acme/app", "issue", 5)
    code_box = {"status": 200}

    def board_handler(url: str, kwargs: dict[str, Any]):
        assert kwargs.get("follow_redirects") is False
        assert "?k=" not in url
        assert (kwargs.get("headers") or {}).get("Authorization") == "Bearer board-secret"
        if code_box["status"] == 401:
            return FakeResponse(401, {})
        return FakeResponse(
            200,
            {"items": [{"url": ref.web_url, "status": "running", "trail": [["test"]]}]},
        )

    board_http = FakeHttpPort(board_handler)
    presence = AiOrgPresence("https://board.example.com/tasks", "board-secret", http=board_http, ttl_sec=0.0)
    first = await presence.lookup(ref)
    assert first is not None and first.state == "running"
    code_box["status"] = 401
    assert await presence.lookup(ref) is None


@pytest.mark.anyio
async def test_cross_plugin_domain_event_roundtrip_does_not_expand_watches(root, tmp_path: Path):
    """End-to-end: forge-collab -> EventBus -> dev-projects lead turn -> settlement -> acknowledge without adding new watches."""
    from neko_plugin_sdk import RunnerResult

    repo = tmp_path / "demo-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "dev"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    seen_prompts: list[str] = []
    fresh_issue = WorkRef("gitlab", "gitlab.example.com", "acme/api", "issue", 88)

    async def fake_run_turn(task, context, progress, cancel, **kwargs):
        seen_prompts.append(task["prompt"])
        return RunnerResult(text=f"Reviewed and opened follow-up {fresh_issue.web_url}.")

    host = await new_host(root)
    host.runtime_executor = fake_run_turn
    try:
        dev_plugin = await enable(host, DEV_PROJECTS)
        forge_plugin = await enable(host, FORGE)
        dp_pkg = sys.modules[dev_plugin.__class__.__module__]
        created = dp_pkg.store.create(
            dp_pkg.models.Create(goal="Demo Project", workdirs=[str(repo)]), "user"
        )
        pid = created["id"]
        # Complete the initial input before starting the event being tested.
        _, initial, _ = dp_pkg.store.claim(pid)
        dp_pkg.store.finish(initial, "done", "ready")

        now_iso = datetime.now(UTC).isoformat()
        old_iso = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
        src = FakeSource()
        issue = WorkRef("gitlab", src.host, "acme/api", "issue", 10)
        src.items[issue.key] = ItemSnapshot(
            ref=issue, title="Main Issue", state="opened", updated_at=old_iso, created_at=old_iso, author="alice"
        )
        src.items[fresh_issue.key] = ItemSnapshot(
            ref=fresh_issue, title="Split Issue", state="opened", updated_at=now_iso, created_at=now_iso, author="alice"
        )
        forge_plugin.sensor.source = src
        forge_plugin.sensor.self_username = "alice"
        forge_plugin.sensor.min_wakeup_interval_sec = 0
        target = f"project:{pid}"
        await forge_plugin.sensor.bind(target, issue, establish_baseline=True)

        src.items[issue.key] = ItemSnapshot(
            ref=issue, title="Main Issue", state="opened", updated_at=now_iso, created_at=old_iso, author="alice"
        )
        src.notes[issue.key] = [NoteItem(201, "bob", "Please review the patch", now_iso)]
        res = await forge_plugin.sensor.poll_once()
        assert res["ok"] and res["new_events"] == 1

        # Wait for delivery as well as settlement. Before the event reaches
        # the project, the pending count alone can also be zero.
        async with asyncio.timeout(15):
            while not seen_prompts or forge_plugin.store.counts()["pending"]:
                await asyncio.sleep(0.05)

        assert len(seen_prompts) == 1
        assert "Please review the patch" in seen_prompts[0]
        assert forge_plugin.store.counts()["pending"] == 0
        assert {w["ref_key"] for w in forge_plugin.store.list_watches(target_id=target)} == {issue.key}
    finally:
        await host.close()


@pytest.mark.anyio
async def test_multi_forge_config_secrets_api_and_domain_hooks(root):
    manifest = json.loads((PLUGIN_ROOT / "plugin.json").read_text())
    props = manifest["config_schema"]["properties"]
    assert props["ignored_bots"]["default"] == DEFAULT_BOTS
    for prefix in ("gitlab_", "github_"):
        assert props[prefix + "access_token"]["x-secret"] is True
    assert not {"forge_type", "base_url", "access_token", "username"} & set(props)
    host = await new_host(root)
    try:
        plugin = await enable(host, FORGE)
        assert plugin.sources == {}
        await host.configure(
            FORGE,
            {
                "gitlab_enabled": True,
                "gitlab_base_url": "https://gl.example.com",
                "gitlab_access_token": "lab-read-token",
                "gitlab_username": "alice",
                "github_enabled": True,
                "github_access_token": "hub-read-token",
                "github_username": "bob",
                "ignored_bots": "custom[bot], Other",
            },
            [],
        )
        gl, gh = ("gitlab", "gl.example.com"), ("github", "github.com")
        assert set(plugin.sources) == {gl, gh}
        assert plugin.sensor.usernames == {gl: "alice", gh: "bob"}
        assert plugin.sources[gl]._token == "lab-read-token"
        assert plugin.sources[gh]._token == "hub-read-token"
        assert plugin.sensor.ignored_bots == {"custom[bot]", "other"}
        assert not any("token" in k for k in plugin.ctx.config)
        urls = ["https://gl.example.com/a/b/-/issues/3", "https://github.com/a/b/pull/4"]
        args = {
            "urls": urls,
            "target_id": "thread:1",
            "intent": "dependency",
            "establish_baseline": False,
        }
        assert not (await plugin.invoke_tool("watch_external", args))["ok"]
        result = await plugin._watch_external(**args)
        assert [w["intent"] for w in result["bound"]] == ["dependency", "dependency"]
        assert b"read-token" not in plugin.store.db_path.read_bytes()
        app = FastAPI()
        app.include_router(plugin.get_api_router())
        with TestClient(app) as client:
            for invalid in ({"intent": "wrong"}, {"urls": []}, {"urls": ["https://other.example.com/a/b/-/issues/3"]}):
                assert client.post("/forge/watches", json={**args, **invalid}).status_code in (400, 422)
            response = client.post("/forge/watches", json={**args, "intent": "mention_only"})
            assert response.json()["bound"][0]["intent"] == "mention_only"
            assert client.post("/forge/watches", json={**args, "intent": "wrong"}).status_code == 422
        await host.configure(FORGE, {"gitlab_enabled": False}, [])
        assert list(plugin.sources) == [gh]
        assert len(plugin.store.list_watches()) == 2
    finally:
        await host.close()


@pytest.mark.anyio
async def test_multisource_parallel_isolated_and_coalesced(tmp_path):
    store = ForgeStore(tmp_path / "db")
    lab, hub = FakeSource(), FakeSource()
    hub.forge, hub.host, hub.identity = "github", "github.com", "carol"
    sources = {(s.forge, s.host): s for s in (lab, hub)}
    entered = {s.host: asyncio.Event() for s in (lab, hub)}
    batches = []

    async def on_batch(target, batch, message):
        batches.append((target, batch, message))
        return True

    async def inbox(src, other):
        entered[src.host].set()
        await asyncio.wait_for(entered[other.host].wait(), timeout=2)
        return []

    lab.fetch_inbox = lambda: inbox(lab, hub)
    hub.fetch_inbox = lambda: inbox(hub, lab)
    sensor = ForgeSensor(store, sources=sources, on_batch=on_batch, min_wakeup_interval_sec=0)
    for src, owner in ((lab, "proj-one"), (hub, "project:proj-one")):
        ref = WorkRef(src.forge, src.host, "a/b", "mr", 1)
        src.items[ref.key] = ItemSnapshot(ref, "test", "opened", "1", author=src.identity)
        await sensor.bind(owner, ref)
        src.items[ref.key] = replace(src.items[ref.key], updated_at="2")
        src.notes[ref.key] = [NoteItem(1, src.identity, "skip", ""), NoteItem(2, "bob", "keep", "")]
    result = await sensor.poll_once()
    assert result["ok"] and result["new_events"] == 2
    assert len(batches) == 1 and len(batches[0][1]) == 2
    assert batches[0][2].count("[own_pr]") == 1
    assert all(e["payload"]["excerpt"] == "keep" for e in batches[0][1])
    store.mark_done([e["event_key"] for e in batches[0][1]])

    async def broken():
        raise RuntimeError("auth token=sk-1234567890abcdefghijklmnop")

    lab.fetch_inbox = broken
    hub.items[ref.key] = replace(hub.items[ref.key], updated_at="3")
    hub.notes[ref.key].append(NoteItem(3, "dave", "new", ""))
    result = await sensor.poll_once()
    assert not result["ok"] and "sk-123" not in result["error"]
    assert len(batches) == 2 and batches[-1][0] == "project:proj-one"
    assert sensor.consecutive_errors == 0


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["mentioned", "directly_addressed", "mention", "review_requested"])
async def test_bound_inbox_forces_unchanged_then_falls_back_once(tmp_path, action):
    src = FakeSource()
    if action in ("mention", "review_requested"):
        src.forge, src.host = "github", "github.com"
    store = ForgeStore(tmp_path / "db")
    ref = WorkRef(src.forge, src.host, "acme/app", "mr", 9)
    src.items[ref.key] = ItemSnapshot(ref, "test", "opened", "unchanged", author="alice")
    sensor = ForgeSensor(store, src)
    await sensor.bind("thread:123", ref)
    await sensor.poll_once()
    before = src.note_fetches
    body = "@alice take a look"
    src.inbox = [InboxEntry("1", action, ref, "bob", "t", body, "")]
    src.notes[ref.key] = [NoteItem(101, "bob", body, "")]
    assert (await sensor.poll_once())["new_events"] == 1
    assert src.note_fetches == before + 1
    assert (await sensor.poll_once())["new_events"] == 0
    assert src.note_fetches == before + 1
    assert [e["kind"] for e in store.pending_events()] == ["comment_added"]
    # An unrelated comment must not suppress the fallback for a missed mention.
    src.notes[ref.key].append(NoteItem(102, "carol", "another review", ""))
    src.inbox.append(InboxEntry("2", action, ref, "bob", "t", "@alice missed", ""))
    assert (await sensor.poll_once())["new_events"] == 2
    src.fail_items.add(ref.key)
    src.inbox.append(InboxEntry("3", action, ref, "bob", "t", "@alice unavailable", ""))
    assert (await sensor.poll_once())["new_events"] == 1
    assert (await sensor.poll_once())["new_events"] == 0
    pending = store.pending_events()
    assert [e["payload"]["inbox_id"] for e in pending if e["kind"] == "inbox_item"] == ["2", "3"]
    assert {e["target_id"] for e in pending} == {"thread:123"}


@pytest.mark.anyio
async def test_child_mr_first_discussion_not_pruned_and_retry_after_failure(tmp_path):
    src = FakeSource()
    store = ForgeStore(tmp_path / "db")
    sensor = ForgeSensor(store, src)
    issue = WorkRef("gitlab", src.host, "a/b", "issue", 7)
    child = replace(issue, kind="mr", iid=8)
    src.items[issue.key] = ItemSnapshot(
        issue, "test", "opened", "1", author="alice", assignees=("bob",)
    )
    assert (await sensor.bind("proj-1", issue))["intent"] == "delegate"
    src.items[issue.key] = replace(src.items[issue.key], updated_at="2")
    mr = ItemSnapshot(child, "fix #7", "opened", "same", author="bob")
    src.items[child.key] = mr
    src.related[issue.key] = [
        mr,
        replace(mr, ref=replace(child, repo="other/repo")),
        replace(mr, ref=replace(child, iid=9), author="other"),
        replace(mr, ref=replace(child, iid=10), title="fix #20"),
    ]
    src.notes[child.key] = [NoteItem(5, "bob", "@alice ready", ""), NoteItem(6, "bob", "noise", "")]
    assert (await sensor.poll_once())["new_events"] == 1
    assert store.find_watch(child.key)["last_updated_at"] == ""
    assert len(store.list_watches()) == 2
    original = src.fetch_notes_since

    async def fail_once(*a, **kw):
        src.fetch_notes_since = original
        raise RuntimeError("unavailable")

    src.fetch_notes_since = fail_once
    await sensor.poll_once()
    assert store.find_watch(child.key)["last_updated_at"] == ""
    assert (await sensor.poll_once())["new_events"] == 1
    assert store.find_watch(child.key)["last_note_id"] == 6
    assert [e["kind"] for e in store.pending_events()] == ["mr_discovered", "comment_added"]
    assert (await sensor.poll_once())["new_events"] == 0


@pytest.mark.anyio
async def test_new_child_and_mention_same_pass_no_orphan_or_duplicate(tmp_path):
    store, src = ForgeStore(tmp_path / "db"), FakeSource()
    sensor = ForgeSensor(store, src)
    issue = WorkRef(src.forge, src.host, "a/b", "issue", 1)
    child = replace(issue, kind="mr", iid=2)
    src.items[issue.key] = ItemSnapshot(issue, "report", "opened", "1", author="alice")
    await sensor.bind("proj-parent", issue)
    await sensor.poll_once()
    src.items[issue.key] = replace(src.items[issue.key], updated_at="2")
    src.items[child.key] = ItemSnapshot(child, "fix #1", "opened", "2", author="bob")
    src.related[issue.key] = [src.items[child.key]]
    src.notes[child.key] = [NoteItem(11, "bob", "@alice ready", "")]
    src.inbox = [InboxEntry("42", "mentioned", child, "bob", "t", "@alice ready", "")]
    assert (await sensor.poll_once())["new_events"] == 2
    assert [e["kind"] for e in store.pending_events(target_id="proj-parent")] == [
        "mr_discovered",
        "comment_added",
    ]
    assert store.counts()["unassigned"] == 0
    assert (await sensor.poll_once())["new_events"] == 0
    src.inbox.append(InboxEntry("43", "build_failed", child, "github-actions[bot]", "CI", "", ""))
    assert (await sensor.poll_once())["new_events"] == 1
    assert store.pending_events()[-1]["kind"] == "mr_attention"


@pytest.mark.anyio
async def test_github_own_pr_reviews_checks_noise_and_independent_event_ids(tmp_path):
    store = ForgeStore(tmp_path / "db")
    ref = WorkRef("github", "github.com", "a/b", "mr", 42)
    pr = {"user": {"login": "ALICE"}, "head": {"sha": "abc"}, "updated_at": "same"}
    comments = [{"id": 99, "body": "old"}]
    inline = [{"id": 2, "path": "old"}]
    reviews = [{"id": 1, "state": "COMMENTED", "body": "history"}]
    runs = [{"status": "in_progress"}]
    notifications = []

    def handler(url, kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["headers"]["Authorization"] == "Bearer test"
        assert kwargs["headers"]["User-Agent"]
        return FakeResponse(
            200,
            {
                "/notifications": notifications,
                "/repos/a/b/pulls/42": pr,
                "/repos/a/b/issues/42/comments": comments,
                "/repos/a/b/pulls/42/comments": inline,
                "/repos/a/b/pulls/42/reviews": reviews,
                "/repos/a/b/commits/abc/check-runs": {"check_runs": runs},
                "/repos/a/b/commits/abc/status": {"total_count": 0},
            }[url.removeprefix("https://api.github.com")],
        )

    http = FakeHttpPort(handler)
    source = GitHubSource(http=http, token="test")
    sensor = ForgeSensor(store, source, self_username="alice")
    watch = await sensor.bind("project:x", ref)
    assert (watch["intent"], watch["last_ci_status"], watch["last_review_id"]) == (
        "own_pr",
        "running",
        1,
    )
    assert (await sensor.poll_once())["new_events"] == 0
    reviews.extend(
        [
            {"id": 2, "user": {"login": "bob"}, "state": "CHANGES_REQUESTED", "body": ""},
            {"id": 3, "state": "APPROVED", "body": "ok"},
            {"id": 4, "state": "COMMENTED"},
        ]
    )
    assert (await sensor.poll_once())["new_events"] == 2  # unchanged PR timestamp
    assert store.find_watch(ref.key)["last_review_id"] == 3
    comments.extend(
        [
            {"id": 100, "user": {"login": "carol"}, "body": "please fix"},
            {"id": 101, "user": {"login": "coderabbitai[bot]"}, "body": "review"},
            {"id": 102, "user": {"login": "github-actions[bot]"}, "body": "spam"},
            {"id": 103, "user": {"login": "alice"}, "body": "self"},
        ]
    )
    inline.append({"id": 100, "user": {"login": "dave"}, "path": "a.py", "body": "line"})
    reviews.append({"id": 100, "state": "COMMENTED", "body": "summary", "user": {"login": "bob"}})
    runs.append({"status": "completed", "conclusion": "failure"})
    assert (await sensor.poll_once())["new_events"] == 5
    watch = store.find_watch(ref.key)
    assert (watch["last_note_id"], watch["last_review_note_id"], watch["last_review_id"]) == (
        103,
        100,
        100,
    )
    assert watch["last_ci_status"] == "failed"
    events = store.pending_events()
    assert sum(e["payload"].get("note_id") == 100 for e in events) == 3
    assert {e["payload"].get("excerpt") for e in events} == {
        None,
        "",
        "ok",
        "please fix",
        "review",
        "line",
        "summary",
    }
    review = next(e for e in events if e["payload"].get("review_state") == "CHANGES_REQUESTED")
    assert "要求修改" in review["summary"]
    runs[:] = [{"status": "completed", "conclusion": "success"}]
    assert (await sensor.poll_once())["new_events"] == 1
    assert store.find_watch(ref.key)["last_ci_status"] == "success"
    # Two real mentions can arrive under the same notification thread id.
    notifications.append(
        {
            "id": "12",
            "updated_at": "a",
            "reason": "mention",
            "repository": {"full_name": "a/b"},
            "subject": {"url": "url/42", "type": "PullRequest"},
        }
    )
    for i, stamp in enumerate(("a", "b"), 104):
        notifications[0]["updated_at"] = stamp
        comments.append({"id": i, "user": {"login": "bob"}, "body": "@alice please review"})
        assert (await sensor.poll_once())["new_events"] == 1
    assert not any(e["kind"] == "inbox_item" for e in store.pending_events())
    assert (await sensor.poll_once())["new_events"] == 0


@pytest.mark.anyio
async def test_gitlab_discussion_pages_cached_headers_and_cap():
    ref = WorkRef("gitlab", "gitlab.com", "a/sub/repo", "mr", 3)

    def handler(url, kwargs):
        assert url.endswith("/projects/a%2Fsub%2Frepo/merge_requests/3/discussions")
        page = kwargs["params"]["page"]
        if page < 5 and kwargs["headers"].get("If-None-Match"):
            return FakeResponse(304)
        return FakeResponse(
            200,
            [{"notes": [{"id": page, "body": "@alice"}]}],
            {"X-Next-Page": str(page + 1) if page < 7 else "", "etag": str(page)},
        )

    http = FakeHttpPort(handler)
    source = GitLabSource("https://gitlab.com", "", http=http)
    assert [n.note_id for n in await source.fetch_notes_since(ref, 0)] == [1, 2, 3, 4, 5, 6, 7]
    assert [n.note_id for n in await source.fetch_notes_since(ref, 4)] == [5, 6, 7]
    assert len(http.calls) == 14


@pytest.mark.anyio
async def test_intents_filter_notes_inbox_edges_and_holds(tmp_path):
    store = ForgeStore(tmp_path / "db")
    src, presence = FakeSource(), FakePresence()
    sensor = ForgeSensor(store, src, presence=presence)
    intents = ["own_pr", "delegate", "dependency", "mention_only", "dependency"]
    refs = [WorkRef("gitlab", src.host, "a/b", "mr", i) for i in range(1, 6)]
    for ref, intent in zip(refs, intents, strict=True):
        src.items[ref.key] = ItemSnapshot(ref, "PR", "opened", "1", author="bob")
        await sensor.bind("proj", ref, intent=intent)
    other = replace(refs[0], kind="issue")
    src.items[other.key] = ItemSnapshot(other, "Issue", "opened", "1", author="bob")
    assert (await sensor.bind("proj", other))["intent"] == "mention_only"
    await sensor.poll_once()
    for ref in refs:
        src.items[ref.key] = replace(
            src.items[ref.key],
            updated_at="2",
            pipeline_status="failed",
            head_sha="abc",
            unmergeable=True,
        )
        src.notes[ref.key] = [
            NoteItem(10, "bob", "ordinary", ""),
            NoteItem(11, "bob", "inline", "", "code:23"),
            NoteItem(12, "bob", "@ALICE question", ""),
            NoteItem(13, "alice", "@alice ping", ""),
            NoteItem(14, "bob", "@alice", "", system=True),
            NoteItem(15, "bob", "@alice-other", ""),
            NoteItem(16, "dependabot[bot]", "spam", ""),
        ]
        presence.statuses[ref.key] = PeerStatus("running")
        presence.holds.append((ref, PeerStatus("hold", "reason")))
        src.inbox.append(InboxEntry(str(ref.iid), "mentioned", ref, "bob", "t", "@ALICE question", ""))
    src.inbox.append(InboxEntry("review", "review_requested", refs[3], "", "", "", ""))
    await sensor.poll_once()
    events = store.pending_events()
    assert not any(e["kind"] == "inbox_item" for e in events)
    assert not any(e["payload"]["intent"] == "dependency" for e in events)
    for intent, expected in (
        ("own_pr", [10, 11, 12, 15]),
        ("delegate", [11, 12]),
        ("mention_only", [12]),
    ):
        assert [
            e["payload"]["note_id"]
            for e in events
            if e["kind"] == "comment_added" and e["payload"]["intent"] == intent
        ] == expected
    assert [e["ref_key"] for e in events if e["kind"] == "peer_hold"] == [refs[1].key]
    assert [e["ref_key"] for e in events if e["kind"] == "mr_attention"] == [
        refs[0].key,
        refs[0].key,
        refs[1].key,
    ]
    for ref in refs:
        src.items[ref.key] = replace(src.items[ref.key], state="closed" if ref == refs[4] else "merged")
    assert (await sensor.poll_once())["new_events"] == 4
    assert (await sensor.poll_once())["new_events"] == 0
    assert [e["kind"] for e in store.pending_events() if e["payload"]["intent"] == "dependency"] == [
        "mr_merged",
        "item_closed",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("intent", ["own_pr", "delegate", "mention_only", "dependency"])
async def test_first_guidance_persisted_only_on_accepted_batch(tmp_path, intent):
    path = tmp_path / "db"
    src, messages = FakeSource(), []

    async def on_batch(target, events, message):
        messages.append(message)
        return len(messages) > 1

    for iid, owner in enumerate(("proj-1", "project:proj-1", "thread:2"), 1):
        store = ForgeStore(path)
        sensor = ForgeSensor(store, src, on_batch=on_batch, min_wakeup_interval_sec=0)
        ref = WorkRef(src.forge, src.host, "a/b", "mr", iid)
        src.items[ref.key] = ItemSnapshot(ref, "PR", "opened", "1")
        await sensor.bind(owner, ref, intent=intent)
        src.items[ref.key] = replace(
            src.items[ref.key], updated_at="2", state="merged" if intent == "dependency" else "opened"
        )
        src.notes[ref.key] = [NoteItem(1, "bob", "@alice fix", "")]
        if iid == 1:
            assert not (await sensor.poll_once())["delivered_targets"]
            assert not store.woke_intents(owner)
        assert (await sensor.poll_once())["delivered_targets"] == [owner]
        pending = store.pending_events(target_id=owner, redeliver_after_sec=0)
        store.mark_done([e["event_key"] for e in pending])
        assert store.woke_intents(owner) == {intent}
    assert [len(m.split(f"[{intent}] ")[1].splitlines()) for m in messages] == [3, 3, 1, 3]


@pytest.mark.anyio
@pytest.mark.parametrize("forge", ["gitlab", "github"])
async def test_branch_hook_promotes_once_and_archive_stops_target(root, forge):
    host = await new_host(root)
    try:
        plugin = await enable(host, FORGE)
        await host.configure(FORGE, {f"{forge}_enabled": True, f"{forge}_username": "alice"}, [])
        src = plugin.sensor.source
        store = plugin.store
        payload = {
            "forge": forge,
            "host": src.host,
            "repo": "a/b",
            "target_id": "thread:slot",
            "branch": "feature/test",
            "intent": "own_pr",
        }
        hook = "dev_projects.branch_watch_requested"
        for branch in (
            "main",
            "master",
            "develop",
            "release/v2",
            "HEAD",
            "Main",
            "refs/heads/main",
            "",
        ):
            await plugin.on_branch_watch_requested(hook, {**payload, "branch": branch})
        assert not store.list_branch_watches()
        await plugin.on_branch_watch_requested(hook, payload)
        await plugin.on_branch_watch_requested(hook, payload)
        assert len(store.list_branch_watches()) == 1
        open_rows = []
        branch_queries = []

        def handler(url, kwargs):
            if url.endswith(("/merge_requests", "/pulls")):
                branch_queries.append((url, kwargs["params"]))
                return FakeResponse(200, open_rows)
            if url.endswith("/9"):
                return FakeResponse(200, {"updated_at": "1"})
            note = {
                "id": 1,
                "body": "first review",
                "user": {"login": "bob"},
                "author": {"username": "bob"},
            }
            if url.endswith("/discussions"):
                return FakeResponse(200, [{"notes": [note]}])
            if url.endswith("/issues/9/comments"):
                return FakeResponse(200, [note])
            return FakeResponse(200, [])

        src._http = FakeHttpPort(handler)
        plugin.sensor.on_batch = None
        assert not (await plugin.sensor.poll_once())["new_events"]
        if forge == "gitlab":
            assert branch_queries == [
                (
                    "https://gitlab.com/api/v4/projects/a%2Fb/merge_requests",
                    {"state": "opened", "source_branch": "feature/test"},
                )
            ]
            open_rows.append({"iid": 9})
        else:
            assert branch_queries == [
                ("https://api.github.com/repos/a/b/pulls", {"state": "open", "head": "a:feature/test"})
            ]
            open_rows.append({"number": 9})
        assert (await plugin.sensor.poll_once())["new_events"] == 1
        assert not store.list_branch_watches()
        watch = store.list_watches()[0]
        assert (watch["target_id"], watch["intent"], watch["iid"]) == ("thread:slot", "own_pr", 9)
        open_rows.clear()
        await plugin.on_branch_watch_requested(hook, payload)
        await plugin.sensor.poll_once()
        assert len(branch_queries) == 2 and len(store.list_watches()) == 1
        await plugin.on_branch_watch_requested(hook, {**payload, "branch": "feature/other"})
        await plugin.on_branch_watch_requested(hook, {**payload, "target_id": "thread:another"})
        keys = [e["event_key"] for e in store.pending_events()]
        store.mark_delivered(keys, delivery_id="one")
        settled = {"delivery_id": "one", "target_id": "thread:slot", "request_id": "turn", "event_keys": keys}
        await plugin.on_delivery_settled(
            "dev_projects.delivery_settled", {**settled, "status": "failed"}
        )
        assert store.pending_events()[0]["status"] == "pending"
        store.mark_delivered(keys, delivery_id="two")
        await plugin.on_delivery_settled(
            "dev_projects.delivery_settled", {**settled, "delivery_id": "two", "status": "archived"}
        )
        await plugin.on_branch_watch_requested(hook, {**payload, "branch": "after/archive"})
        assert not store.list_watches() and not store.pending_events()
        assert [w["target_id"] for w in store.list_branch_watches()] == ["thread:another"]
        assert store.counts()["pending"] == 0
    finally:
        await host.close()


@pytest.mark.anyio
async def test_legacy_watch_migration_idempotent_unchanged_and_redacted(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    src = FakeSource()
    ref = WorkRef("gitlab", src.host, "a/b", "mr", 2)
    token = "sk-1234567890abcdefghijklmnop"
    snap = ItemSnapshot(ref, "old", "opened", "unchanged", author="alice")
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE forge_watches (
            ref_key TEXT PRIMARY KEY, target_id TEXT, forge TEXT, host TEXT, repo TEXT,
            kind TEXT, iid INTEGER, title TEXT, item_created_at TEXT, last_updated_at TEXT,
            last_note_id INTEGER, last_review_note_id INTEGER, last_head_sha TEXT,
            last_ci_status TEXT, last_state TEXT, last_unmergeable INTEGER, project_id INTEGER,
            parent_ref_key TEXT, auto_discovered INTEGER, ignored INTEGER,
            assignees_json TEXT, created_at TEXT, updated_at TEXT
        )""")
        db.execute(
            """INSERT INTO forge_watches VALUES (
            ?, 'proj-old', 'gitlab', ?, 'a/b', 'mr', 2, 'old', '', 'unchanged',
            13, 7, '', '', 'opened', 0, NULL, '', 0, 0, '[]', '', ''
        )""",
            (ref.key, ref.host),
        )
    store = ForgeStore(path)
    store = ForgeStore(path)
    watch = store.list_watches(target_id="project:proj-old")[0]
    assert (watch["last_note_id"], watch["last_review_note_id"], watch["last_review_id"]) == (13, 7, 0)
    src.items[ref.key] = replace(snap, title=f"title {token}")
    src.notes[ref.key] = [NoteItem(13, "bob", "old", ""), NoteItem(14, "bob", "fix " + token, "")]
    assert (await ForgeSensor(store, src).poll_once())["new_events"] == 1
    assert store.find_watch(ref.key)["intent"] == "own_pr"
    assert store.pending_events()[0]["payload"]["excerpt"] == "fix [已脱敏]"
    assert token.encode() not in path.read_bytes()
    store.archive_target("project:proj-old")
    assert not store.pending_events() and not store.list_watches()


@pytest.mark.anyio
async def test_first_inbox_pass_keeps_post_bind_mention_but_not_historical_todos(tmp_path):
    store, src = ForgeStore(tmp_path / "db"), FakeSource()
    ref = WorkRef(src.forge, src.host, "a/b", "mr", 1)
    src.items[ref.key] = ItemSnapshot(ref, "test", "opened", "same")
    sensor = ForgeSensor(store, src)
    await sensor.bind("thread:first", ref, intent="mention_only")
    now = datetime.now(UTC)
    current = InboxEntry("new", "mentioned", ref, "bob", "t", "@alice new", now.isoformat())
    src.inbox = [
        current,
        replace(current, inbox_id="unbound", ref=replace(ref, iid=2)),
        replace(current, inbox_id="old", created_at=(now - timedelta(days=1)).isoformat()),
    ]
    assert (await sensor.poll_once())["new_events"] == 1
    assert store.pending_events()[0]["payload"]["inbox_id"] == "new"
    assert (await sensor.poll_once())["new_events"] == 0


@pytest.mark.anyio
async def test_explicit_watch_hook_delivery_payload_and_ignored_bot(root):
    host = await new_host(root)
    try:
        plugin = await enable(host, FORGE)
        src = FakeSource()
        plugin.sensor.source = src
        plugin.sensor.ignored_bots = {"custom[bot]"}
        ref = WorkRef(src.forge, src.host, "a/b", "mr", 22)
        src.items[ref.key] = ItemSnapshot(ref, "review", "opened", "1", author="bob")
        await plugin.on_watch_requested(
            "dev_projects.watch_requested",
            {
                "target_id": "thread:test",
                "urls": [ref.web_url],
                "intent": "own_pr",
            },
        )
        await plugin.sensor.poll_once()
        src.items[ref.key] = replace(src.items[ref.key], updated_at="2")
        src.notes[ref.key] = [
            NoteItem(1, "custom[bot]", "noise", ""),
            NoteItem(2, "bob", "fix it", ""),
        ]
        src.inbox = [InboxEntry("1", "mentioned", ref, "custom[bot]", "t", "@alice", "")]
        published = []
        emit = plugin.ctx.emit_domain_event

        def record(event, data):
            published.append((event, data))
            return emit(event, data)

        plugin.ctx.emit_domain_event = record
        assert (await plugin.sensor.poll_once())["delivered_targets"] == ["thread:test"]
        event, data = published[0]
        assert event == "forge_collab.batch_ready"
        assert set(data) == {"target_id", "event_keys", "attempt", "count", "message", "delivery_id"}
        assert data["attempt"] == 1
        assert data["count"] == 1 and data["event_keys"] == [f"note:{ref.key}:2"]
        assert "[own_pr]" in data["message"] and "fix it" in data["message"]
    finally:
        await host.close()


@pytest.mark.anyio
async def test_mention_only_not_swallowed_when_identity_probe_fails(tmp_path):
    store, src = ForgeStore(tmp_path / "db"), FakeSource()
    src.identity = ""
    ref = WorkRef(src.forge, src.host, "a/b", "issue", 55)
    src.items[ref.key] = ItemSnapshot(ref, "t", "opened", "1")
    sensor = ForgeSensor(store, src)
    await sensor.bind("project:p1", ref, intent="mention_only")
    await sensor.poll_once()  # establish inbox baseline
    src.items[ref.key] = ItemSnapshot(ref, "t", "opened", "2")
    src.notes[ref.key] = [NoteItem(42, "bob", "@alice hi", "2")]
    src.inbox = [InboxEntry("123", "mentioned", ref, "bob", "t", "@alice hi", "2")]
    res = await sensor.poll_once()
    assert res["new_events"] == 1
    assert store.pending_events()[0]["payload"]["inbox_id"] == "123"
    # Cursors were not blindly advanced past note 42 while identity was unknown.
    assert store.find_watch(ref.key)["last_note_id"] == 0


@pytest.mark.anyio
async def test_github_inline_review_without_summary_body_wakes_own_pr(tmp_path):
    store = ForgeStore(tmp_path / "db")
    src = FakeSource()
    src.forge, src.host, src.identity = "github", "github.com", "alice"
    ref = WorkRef("github", "github.com", "o/r", "mr", 7)
    src.items[ref.key] = ItemSnapshot(ref, "pr", "opened", "2026-01-01T00:00:00Z", author="alice", user_notes_count=0)
    sensor = ForgeSensor(store, src)
    await sensor.bind("thread:t1", ref, intent="own_pr")
    await sensor.poll_once()
    # Inline comment arrives: review_comments increments, updated_at stays unchanged, no summary review.
    src.items[ref.key] = replace(src.items[ref.key], user_notes_count=1)
    src.notes[ref.key] = [NoteItem(99, "bob", "inline nit", "2026-01-01T00:00:00Z", location="a.py:10")]
    res = await sensor.poll_once()
    assert res["new_events"] == 1
    assert store.pending_events()[0]["kind"] == "comment_added"
    assert store.find_watch(ref.key)["last_review_note_id"] == 99


@pytest.mark.anyio
async def test_failed_delivery_keeps_full_brief_and_increments_attempt_on_retry(tmp_path):
    store, src = ForgeStore(tmp_path / "db"), FakeSource()
    src.identity = "alice"
    ref = WorkRef(src.forge, src.host, "a/b", "mr", 9)
    src.items[ref.key] = ItemSnapshot(ref, "pr", "opened", "1", author="alice")
    delivered = []

    async def on_batch(target_id, events, message):
        delivered.append((target_id, [e["attempts"] for e in events], message))
        return True

    sensor = ForgeSensor(store, src, on_batch=on_batch, min_wakeup_interval_sec=0)
    await sensor.bind("project:p1", ref, intent="own_pr")
    src.items[ref.key] = ItemSnapshot(ref, "pr", "opened", "2", author="alice", user_notes_count=1)
    src.notes[ref.key] = [NoteItem(10, "bob", "please fix", "2")]
    await sensor.poll_once()
    assert len(delivered) == 1
    # Simulate downstream failure -> mark_retryable -> retry keeps identical full brief (not marked woke yet).
    key = f"note:{ref.key}:10"
    store.mark_retryable([key])
    await sensor.poll_once()
    assert len(delivered) == 2
    assert delivered[0][2] == delivered[1][2]
    assert delivered[1][1] == [1]
    # After done, woke_intents is recorded and next new event gets concise brief.
    store.mark_done([key])
    assert "own_pr" in store.woke_intents("project:p1")


@pytest.mark.anyio
async def test_digest_cache_invalidated_on_watch_poll_and_ack(root):
    host = await new_host(root)
    try:
        plugin = await enable(host, FORGE)
        src = FakeSource()
        plugin.sensor.source = src
        ref = WorkRef(src.forge, src.host, "a/b", "issue", 88)
        src.items[ref.key] = ItemSnapshot(ref, "t", "opened", "1", author="alice")
        calls = []
        plugin.ctx._invalidate_digest_cache = lambda: calls.append(1)
        await plugin._follow("add", [ref.web_url], project="p1")
        assert len(calls) == 1
        src.items[ref.key] = ItemSnapshot(ref, "t", "opened", "2", author="alice", user_notes_count=1)
        src.notes[ref.key] = [NoteItem(5, "bob", "reply", "2")]
        await plugin.sync_now()
        assert len(calls) == 2
        attempt, = plugin.store.pending_events(redeliver_after_sec=0)
        await plugin.on_delivery_settled("", {"delivery_id": attempt["delivery_id"], "target_id": "project:p1", "event_keys": [f"note:{ref.key}:5"], "status": "accepted"})
        assert len(calls) == 3
        await plugin._follow("remove", [ref.web_url], project="p1")
        assert len(calls) == 4
    finally:
        await host.close()


@pytest.mark.anyio
async def test_decision_card_events_survive_plugin_restart(root):
    host = await new_host(root)
    try:
        plugin = await enable(host, FORGE)
        ref = WorkRef("gitlab", "gl.example.com", "a/b", "issue", 99)
        plugin.store.enqueue_events([ForgeEvent("ev:restart:1", "", ref, "inbox_item", "notice", {})])
        await plugin.open_inbox()
        await plugin.on_unload()
        await plugin.on_load()
        res = await plugin.resolve_attention_decision(
            item_key(ref.key), option_id="dismiss", resolution_text="", mode="option", expected_revision=1
        )
        assert res["ok"] is True
        assert plugin.store.pending_events() == []
    finally:
        await host.close()


@pytest.mark.anyio
async def test_github_reviews_error_keeps_watch_unpruned_for_retry(tmp_path):
    store = ForgeStore(tmp_path / "db")
    src = FakeSource()
    src.forge, src.host, src.identity = "github", "github.com", "alice"
    ref = WorkRef("github", "github.com", "o/r", "mr", 12)
    src.items[ref.key] = ItemSnapshot(ref, "pr", "opened", "2026-01-01T00:00:00Z", author="alice")

    async def fail_reviews(*_a, **_kw):
        raise PluginHttpError("GitHub HTTP 500")

    src.fetch_reviews_since = fail_reviews
    sensor = ForgeSensor(store, src)
    await sensor.bind("project:p1", ref, intent="own_pr")
    await sensor.poll_once()
    # Because _reviews failed, last_updated_at must be cleared so next poll retries.
    assert store.find_watch(ref.key)["last_updated_at"] == ""


@pytest.mark.anyio
async def test_304_without_cached_payload_retries_without_etag():
    seen_headers = []

    def handler(url, kwargs):
        seen_headers.append(dict(kwargs.get("headers") or {}))
        if len(seen_headers) == 1:
            return FakeResponse(304, None)
        return FakeResponse(200, {"username": "alice"})

    src = GitLabSource("https://gl.example.com", "tok", http=FakeHttpPort(handler))
    src._etag._store["https://gl.example.com/api/v4/user"] = ("W/\"e1\"", None)
    assert await src.probe_identity() == "alice"
    assert "If-None-Match" in seen_headers[0]
    assert "If-None-Match" not in seen_headers[1]


@pytest.mark.anyio
async def test_real_event_bus_causal_chain_allows_attempt2_delivery_settled(root, tmp_path):
    """Real EventBus A->B->A guard must not drop attempt=2 delivery_settled receipt."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    host = await new_host(root)
    try:
        from neko_plugin_sdk import RunnerResult

        async def idle(*args, **kwargs):
            return RunnerResult(text="ready")

        host.runtime_executor = idle
        forge_plugin = await enable(host, FORGE)
        dev_plugin = await enable(host, DEV_PROJECTS)
        app = FastAPI()
        app.include_router(dev_plugin.get_api_router(), prefix="/api/plugins/neko-plugin-dev-projects/api")
        api_client = TestClient(app)
        created = api_client.post(
            "/api/plugins/neko-plugin-dev-projects/api/projects",
            json={"goal": "Chain Test", "workdirs": [str(repo)]},
        )
        assert created.status_code in (200, 201)
        pid = created.json()["id"]
        rev = created.json()["revision"]
        # Archive the project so attempt=2 triggers the immediate archived settlement path
        # inside dev-projects' EventBus hook (where _CAUSAL_CHAIN contains forge-collab).
        # Simulate a lost initial receipt. The normal PATCH now settles even without watches.
        projects = sys.modules[dev_plugin.__class__.__module__]
        projects.store.update(pid, projects.models.Update(expected_revision=rev, action="archive"))

        ref = WorkRef("gitlab", "gl.example.com", "a/b", "mr", 77)
        forge_plugin.store.upsert_watch(ref, f"project:{pid}", intent="own_pr")
        forge_plugin.store.enqueue_events(
            [ForgeEvent("ev:chain:1", f"project:{pid}", ref, "comment_added", "new note", {})]
        )
        # Mark first attempt delivered, then simulate retry attempt=2 over real EventBus.
        forge_plugin.store.mark_delivered(["ev:chain:1"])
        forge_plugin.store.mark_delivered(["ev:chain:1"], delivery_id="retry")
        assert forge_plugin.ctx.emit_domain_event(
            "forge_collab.batch_ready",
            {
                "target_id": f"project:{pid}",
                "delivery_id": "retry",
                "event_keys": ["ev:chain:1"],
                "attempt": 2,
                "count": 1,
                "message": "retry message",
            },
        ) is True

        for _ in range(50):
            if forge_plugin.store.has_meta(f"archived:project:{pid}"):
                break
            await asyncio.sleep(0.02)
        assert forge_plugin.store.has_meta(f"archived:project:{pid}")
        assert forge_plugin.store.pending_events(target_id=f"project:{pid}") == []
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("miss_archive", [False, True])
async def test_project_restore_when_git_offline(root, miss_archive):
    host = await new_host(root)
    try:
        dev = await enable(host, DEV_PROJECTS)
        git = await enable(host, FORGE)
        projects = sys.modules[dev.__class__.__module__]
        pid = projects.store.create(projects.models.Create(goal="核对归档"), "user")["id"]
        projects.store.finish(projects.store.claim(pid)[1], "done", "已核对")
        target = "project:" + pid
        ref = WorkRef("gitlab", "gitlab.example.com", "acme/api", "mr", 508)
        git.store.upsert_watch(ref, target)
        git.store.upsert_branch_watch(target, ref.forge, ref.host, ref.repo, "feature/example")
        if miss_archive:
            await host.enable(FORGE, False)
        await projects.runtime.update(pid, projects.models.Update(expected_revision=1, action="archive"))
        if not miss_archive:
            async with asyncio.timeout(5):
                while projects.forge.pending_resets():
                    await asyncio.sleep(.02)
            assert git.store.has_meta("archived:" + target)
            await host.enable(FORGE, False)
        await projects.runtime.update(pid, projects.models.Update(expected_revision=2, action="unarchive"))
        projects.forge.confirm_reset(pid, 2)  # Stale ACK cannot acknowledge restoration.
        assert projects.forge.pending_resets()[0]["watch_reset"] == 3
        if miss_archive:
            await host.reload(DEV_PROJECTS)
            projects = sys.modules[host.get(DEV_PROJECTS).instance.__class__.__module__]
        await host.enable(FORGE, True, host.get(FORGE).fingerprint, confirm=True)
        git = host.get(FORGE).instance
        async with asyncio.timeout(8):
            while projects.forge.pending_resets():
                await asyncio.sleep(.02)
        assert not git.store.has_meta("archived:" + target)
        assert not git.store.find_watch(ref.key) and not git.store.list_branch_watches()
        assert not projects.forge.watches(pid)
        git.store.upsert_watch(ref, target)
        for revision in (3, 2):
            git.store.reset_project_watches(target, revision, archived=revision == 2)
        assert git.store.find_watch(ref.key) and not git.store.has_meta("archived:" + target)
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("installation", ["local", "registry"])
async def test_scoped_git_changes_resume_only_project(root, monkeypatch, installation):
    from uuid import uuid4

    from backend.core import storage
    from backend.runtime.lead import LeadTurn
    from neko_plugin_sdk import RunnerResult

    host = await new_host(root)
    prompts = []

    async def lead(task, context, progress, cancel, **kwargs):
        prompts.append(task["prompt"])
        return RunnerResult(text="已核对")

    host.runtime_executor = lead
    try:
        dev = await enable(host, DEV_PROJECTS, installation)
        git = await enable(host, FORGE, installation)
        projects = sys.modules[dev.__class__.__module__]
        pid = projects.store.create(projects.models.Create(goal="MixCode"), "user")["id"]
        _, initial, _ = projects.store.claim(pid)
        projects.store.finish(initial, "done", "准备完毕")
        source = FakeSource()
        git.sensor.source = source
        ref = WorkRef(source.forge, source.host, "mix/backend", "mr", 508)
        source.items[ref.key] = ItemSnapshot(ref, "修复", "opened", "1", author="alice",
                                             head_sha="911b74bda5", pipeline_status="running")
        git.sensor.min_wakeup_interval_sec = 0
        turn = LeadTurn(dev.ctx.runtime._owners, f"{DEV_PROJECTS}/{pid}", uuid4(), asyncio.Event(), root)
        turn.instruction = "关注本项目的合并请求"
        turn.direct_input = True
        assert "watch" not in turn.schemas
        assert "project_id" not in turn.schemas["follow_git"]["function"]["parameters"]["properties"]
        exposed = [x["function"]["name"] for x in host.schemas() if x["function"]["name"].endswith("follow_git")]
        assert len(exposed) == 1 and host.binding(exposed[0])[2] is git
        assert not (await dev.invoke_tool("follow_git", {"project_id": pid, "action": "list"}))["ok"]
        assert not (await turn.invoke("follow_git", {
            "project_id": "other", "action": "add", "urls": [ref.web_url],
        }, "foreign"))["ok"]
        add = {"action": "add", "urls": [ref.web_url]}
        result = await turn.invoke("follow_git", add, "add")
        assert result["ok"], result
        assert result["data"]["items"][0]["status"] == "active"
        assert git.store.find_watch(ref.key)["follow_mode"] == "continuous"
        assert not (await git._follow("add", [ref.web_url]))["ok"]
        target = "project:" + pid
        assert git.store.upsert_branch_watch(target, ref.forge, ref.host, ref.repo, "feature/test")
        archived = await projects.runtime.update(pid, projects.models.Update(expected_revision=1, action="archive"))
        async with asyncio.timeout(4):
            while not git.store.has_meta("archived:" + target):
                await asyncio.sleep(.02)
        assert not git.store.find_watch(ref.key)
        assert not git.store.upsert_branch_watch(target, ref.forge, ref.host, ref.repo, "another")
        await projects.runtime.update(pid, projects.models.Update(
            expected_revision=archived["revision"], action="unarchive"
        ))
        async with asyncio.timeout(4):
            while git.store.has_meta("archived:" + target) or projects.forge.pending_resets():
                await asyncio.sleep(.02)
        assert git.store.find_watch(ref.key, include_ignored=True)["ignored"]
        assert not git.store.list_branch_watches()
        source.items[ref.key] = replace(source.items[ref.key], head_sha="fresh")
        result = await turn.invoke("follow_git", add, "re-add")
        assert result["ok"] and git.store.find_watch(ref.key)["last_head_sha"] == "fresh"
        failed_ref = WorkRef(source.forge, source.host, "mix/backend", "mr", 509)
        source.fail_items.add(failed_ref.key)
        partial = await turn.invoke(
            "follow_git", {"action": "add", "urls": [ref.web_url, failed_ref.web_url]}, "retry",
        )
        assert not partial["ok"] and [i["status"] for i in partial["data"]["items"]] == ["active", "failed"]
        assert "sk-1234567890" not in str(partial)
        assert not (await turn.invoke("follow_git", {"action": "list"}, "obsolete"))["ok"]
        page = await turn.invoke("inspect_project", {"section": "watches"}, "list")
        assert page["ok"] and page["data"]["watches"][0]["ref_key"] == ref.key
        assert not (await turn.invoke("inspect_project", {"section": "watches", "project_id": "other"}, "x"))["ok"]
        async with asyncio.timeout(4):
            while not projects.api.external_watches(pid)["watches"]:
                await asyncio.sleep(.02)
        monitoring = projects.api.room(pid)["monitoring"]
        assert monitoring["total"] == 1 and monitoring["automatic"] is False
        initial_check = monitoring["items"][0]["checked_at"]
        assert initial_check and monitoring["items"][0]["last_ci_status"] == "running"
        source.fail_items.add(ref.key)
        assert not (await git.sync_now()).ok
        async with asyncio.timeout(4):
            while not projects.api.room(pid)["monitoring"]["items"][0]["check_failed"]:
                await asyncio.sleep(.02)
        assert projects.api.room(pid)["monitoring"]["items"][0]["checked_at"] == initial_check
        assert not prompts
        source.fail_items.clear()
        for n in (1, 2, 3):
            if n == 1:
                source.notes[ref.key] = [NoteItem(55, "reviewer", "请补充迁移检查", "2")]
                source.items[ref.key] = replace(source.items[ref.key], updated_at="2")
            if n == 3:
                source.items[ref.key] = replace(source.items[ref.key], state="merged")
            else:
                source.items[ref.key] = replace(source.items[ref.key], pipeline_status="failed", pipeline_id=str(n))
            assert (await git.sync_now()).data["new_events"] == (2 if n == 1 else 1)
            async with asyncio.timeout(4):
                while len(prompts) < n or git.store.counts()["pending"] or projects.store.read(pid)["status"] != "idle":
                    await asyncio.sleep(.02)
            assert (await git.sensor.poll_once())["new_events"] == 0
            assert len(prompts) == n and "Git 更新" in prompts[-1]
            if n == 1:
                assert "请补充迁移检查" in prompts[-1]
            cards = [m for m in projects.api.messages(pid)["items"] if m.get("changes")]
            assert len(cards) == n and "event_keys" not in cards[-1]
            assert cards[-1]["changes"][0]["ref"] == ref.key
        async with asyncio.timeout(4):
            while projects.api.room(pid)["monitoring"]["items"][0]["last_state"] != "merged":
                await asyncio.sleep(.02)
        current = projects.api.room(pid)["monitoring"]["items"][0]
        assert not current["check_failed"] and current["checked_at"] > initial_check
        with storage.database() as db:
            assert not db.execute("SELECT 1 FROM continuation_plans").fetchone()
            assert not db.execute("SELECT 1 FROM messages WHERE NOT system_record").fetchone()
        assert (await turn.invoke("follow_git", {"action": "remove", "urls": [ref.web_url]}, "remove"))["ok"]
        async with asyncio.timeout(4):
            while projects.api.external_watches(pid)["watches"]:
                await asyncio.sleep(.02)
    finally:
        await host.close()


@pytest.mark.anyio
async def test_personal_git_and_project_follow_use_main_continuations(root, monkeypatch):
    from backend.agent.tools import execute_tool
    from backend.core import storage
    from backend.plugins import manager
    from backend.runtime import continuations
    from backend.safety.policy import SafetyContext, safety_context

    host = await new_host(root)
    monkeypatch.setattr(manager, "host", lambda: host)
    try:
        dev = await enable(host, DEV_PROJECTS)
        git = await enable(host, FORGE)
        monkeypatch.setattr(git.ctx, "config", dict(git.ctx.config, action_merged="ignore"))
        projects = sys.modules[dev.__class__.__module__]
        pid = projects.store.create(projects.models.Create(goal="MixCode"), "user")["id"]
        source = FakeSource()
        git.sensor.source = source
        ref = WorkRef(source.forge, source.host, "mix/backend", "mr", 508)
        source.items[ref.key] = ItemSnapshot(ref, "修复", "opened", "1", author="alice", head_sha="abc")
        with storage.database() as db:
            mid = db.execute("""INSERT INTO messages(domain,content,reply,created_at,archived)
                    VALUES('work','合入后检查，项目完成再独立验收','',CURRENT_TIMESTAMP,0)""").lastrowid
            turn = storage.fetch_turn(db, mid)

        approvals = []

        async def call(plugin, name, **args):
            with safety_context(SafetyContext(scope_type="main_chat", message_id=mid)):
                ok, result, _, _ = await asyncio.to_thread(
                    execute_tool, f"plugin__{plugin}__{name}", args, turn, request_approval=lambda name, *_: approvals.append(name) or "",
                )
            assert ok, result
            return result

        await call(FORGE, "follow_git", action="add", urls=[ref.web_url], continue_with="检查合入")
        await call(DEV_PROJECTS, "follow_project", action="add", project_id=pid, continue_with="独立验收")
        assert len(continuations.listing()) == 2
        assert f"plugin__{FORGE}__follow_git" in approvals
        approvals.clear()
        assert (await call(FORGE, "list_git_watches"))["total"] == 1
        assert not approvals
        assert not (await git.invoke_tool("list_git_watches", {"action": "remove"}))["ok"]
        assert git.store.find_watch(ref.key)
        with pytest.raises(ValueError):
            await git.sensor.bind("project:" + pid, ref)
        source.items[ref.key] = replace(source.items[ref.key], state="closed")
        await git.sensor.poll_once()
        assert not continuations.has_ready()
        source.items[ref.key] = replace(source.items[ref.key], state="merged")
        await git.sensor.poll_once()
        assert not git.store.find_watch(ref.key)
        cont, first = continuations.next_turn()
        assert first["content"].endswith("检查合入")
        assert first["_continuation_context"]["source"] == FORGE
        continuations.finish_delivery(cont, first["id"], stopped=True)
        projects.store.update(pid, projects.models.Update(expected_revision=1, summary="已换包", announce="milestone"))
        projects.runtime.flush_announcements()
        assert not continuations.has_ready()
        projects.store.update(pid, projects.models.Update(expected_revision=2, summary="可以核对", announce="ready_for_review"))
        projects.runtime.flush_announcements()
        assert continuations.next_turn()[1]["content"].endswith("独立验收")
        assert not (await call(DEV_PROJECTS, "follow_project", action="list"))["items"][0]["waiting"]
    finally:
        await host.close()


@pytest.mark.anyio
async def test_activity_notification_does_not_start_chat_and_remove_stops_polling(root, monkeypatch):
    from backend.core import storage

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        receiver = FakeAnalyze()
        monkeypatch.setattr(git.ctx.attention, "analyze", receiver, raising=False)
        source = FakeSource()
        git.sensor.source = source
        ref = WorkRef(source.forge, source.host, "mix/web", "mr", 141)
        source.items[ref.key] = ItemSnapshot(ref, "修改", "opened", "1", head_sha="abc", pipeline_status="running")
        args = dict(action="add", urls=[ref.web_url], when="activity")
        assert (await git.invoke_tool("follow_git", args))["ok"]
        source.items[ref.key] = replace(source.items[ref.key], pipeline_status="failed", pipeline_id="123")
        await git.sensor.poll_once()
        await git.sensor.poll_once()
        assert not git.store.find_watch(ref.key)
        assert not receiver.calls
        with storage.database() as db:
            assert db.execute("SELECT count(*) FROM attention_items WHERE item_key LIKE 'notify:%'").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM continuation_plans").fetchone()[0] == 0
        assert (await git.invoke_tool("follow_git", args))["ok"]
        assert (await git.invoke_tool("follow_git", dict(action="remove", urls=[ref.web_url])))["removed"]
        assert not git.store.find_watch(ref.key)
    finally:
        await host.close()


@pytest.mark.anyio
async def test_monitoring_and_manual_check_are_separate(root, monkeypatch):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        manifest = host.get(FORGE).manifest
        assert manifest["name"] == "Git 协作"
        fields = manifest["config_schema"]["properties"]
        assert all("加密" not in f["description"] and "本机" in f["description"]
                   for f in fields.values() if f.get("x-secret"))
        assert "包括第一次发送" in fields["max_delivery_attempts"]["description"]
        assert fields["poll_interval_sec"]["maximum"] == 3600
        assert not fields["poll_enabled"]["default"]
        assert "后台检查" in fields["github_enabled"]["description"]
        review_hint = fields["action_commit_pushed"]["description"]
        assert "Neko 设置中的「外部事件评审」" in review_hint
        assert "默认关闭" in review_hint and "不会自动向 PR 发布评论" in review_hint
        assert "请先连接" in (await git.sync_now()).error
        assert "请先连接" in (await git.test_connection()).error
        source = FakeSource()
        git.sensor.source = source
        ref = WorkRef(source.forge, source.host, "mix/backend", "mr", 485)
        source.items[ref.key] = ItemSnapshot(ref, "换包", "opened", "1")
        result = await git._follow("add", [ref.web_url])
        assert not result["automatic"] and "手动检查" in result["notice"]
        assert "后台检查已关闭" in git.get_status_panel()["summary"]
        assert (await git.sync_now()).ok
        assert git._poll_delay() == 180
        for interval in (30, 900, 1800, 3600):
            monkeypatch.setattr(git, "ctx", replace(git.ctx, config={"poll_interval_sec": interval, "poll_enabled": True}))
            assert git._poll_delay() == interval
            assert git._poll_delay(3) == min(3600, interval * 8)
            assert git._monitoring() == {"automatic": True, "interval": interval}
            assert str(interval) in git.get_status_panel()["summary"]
    finally:
        await host.close()


@pytest.mark.anyio
async def test_follow_git_continuous_main_and_single_owner(root):
    from backend.core import storage

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        source = FakeSource()
        git.sensor.source = source
        ref = WorkRef(source.forge, source.host, "mix/app", "mr", 7)
        source.items[ref.key] = ItemSnapshot(ref, "修复", "opened", "1", head_sha="123", pipeline_status="running")
        args = {"action": "add", "urls": [ref.web_url], "mode": "continuous"}
        assert not (await git.invoke_tool("follow_git", {**args, "continue_with": "x"}))["ok"]
        assert not (await git.invoke_tool("follow_git", {**args, "project": "other"}))["ok"]
        first = await git.invoke_tool("follow_git", args)
        assert first["ok"] and first["items"][0]["when"] == "activity"
        target = git.store.find_watch(ref.key)["target_id"]
        assert (await git.invoke_tool("follow_git", args))["ok"]
        assert not (await git._follow(**args, project="other"))["ok"]
        assert not (await git._follow("remove", [ref.web_url], project="other"))["ok"]
        for state in ("failed", "success"):
            source.items[ref.key] = replace(source.items[ref.key], pipeline_status=state)
            assert (await git.sensor.poll_once())["new_events"] == 1
            assert (await git.sensor.poll_once())["new_events"] == 0
            assert git.store.find_watch(ref.key)["target_id"] == target
        with storage.database() as db:
            assert db.execute("SELECT count(*) FROM attention_items WHERE item_key LIKE 'notify:%'").fetchone()[0] == 2
            assert db.execute("SELECT count(*) FROM continuation_plans").fetchone()[0] == 0
        assert (await git._follow("remove", [ref.web_url]))["removed"]
        assert not git.store.find_watch(ref.key)
    finally:
        await host.close()


@pytest.mark.anyio
async def test_project_once_needs_matching_receipt_and_does_not_cancel_neighbors(root):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        source = FakeSource()
        git.sensor.source = source
        refs = [WorkRef(source.forge, source.host, "mix/backend", "mr", i) for i in (7, 3)]
        for ref in refs:
            source.items[ref.key] = ItemSnapshot(ref, "修复", "opened", "1", head_sha="abc")
            result = await git._follow("add", [ref.web_url], project="p", when="merged", mode="once")
            assert result["ok"]
        ref = refs[0]
        assert not (await git._follow("remove", [ref.web_url]))["ok"]
        source.items[ref.key] = replace(source.items[ref.key], state="closed")
        assert (await git.sensor.poll_once())["new_events"] == 0
        source.items[ref.key] = replace(source.items[ref.key], state="merged")
        git.sensor.on_batch = None
        assert (await git.sensor.poll_once())["new_events"] == 1
        key = git.store.pending_events()[0]["event_key"]
        git.store.mark_delivered([key], delivery_id="old")
        data = {"target_id": "project:p", "event_keys": [key], "status": "accepted", "delivery_id": "old"}
        await git.on_delivery_settled("", {**data, "target_id": "project:q"})
        await git.on_delivery_settled("", {**data, "status": "failed"})
        git.store.mark_delivered([key], delivery_id="new")
        for status in ("archived", "missing", "failed", "unavailable", "done", "accepted"):
            await git.on_delivery_settled("", {**data, "status": status})
        assert git.store.find_watch(ref.key)
        assert git.store.has_active_delivery("project:p", cooldown_sec=60)
        data["delivery_id"] = "new"
        await git.on_delivery_settled("", data)
        assert not git.store.find_watch(ref.key)
        assert git.store.find_watch(refs[1].key)
        source.items[ref.key] = replace(source.items[ref.key], state="opened")
        assert (await git._follow("add", [ref.web_url], project="p", mode="once"))["ok"]
        await git.on_delivery_settled("", data)
        assert git.store.find_watch(ref.key)
    finally:
        await host.close()


@pytest.mark.anyio
async def test_github_external_ci_and_skipped_checks():
    runs = []
    status = {"total_count": 0, "state": "pending"}

    def handler(url, kwargs):
        assert kwargs["headers"]["User-Agent"]
        if url.endswith("/check-runs"):
            return FakeResponse(200, {"check_runs": runs})
        assert url.endswith("/status")
        return FakeResponse(200, status)

    source = GitHubSource(http=FakeHttpPort(handler))
    assert await source._check_status("a/b", "abc") == ("", "")
    runs.append({"status": "completed", "conclusion": "skipped"})
    assert await source._check_status("a/b", "abc") == ("skipped", "")
    status.update(total_count=1, state="failure", statuses=[{"id": 17, "state": "failure"}])
    assert await source._check_status("a/b", "abc") == ("failed", "17")
    status.update(state="pending")
    assert await source._check_status("a/b", "abc") == ("running", "")
    status.update(state="success")
    assert await source._check_status("a/b", "abc") == ("success", "")


@pytest.mark.anyio
async def test_project_two_pr_updates_and_repeat_poll(root):
    from uuid import uuid4

    from backend.runtime.lead import LeadTurn
    from neko_plugin_sdk import RunnerResult

    host = await new_host(root)
    turns = []

    async def lead(task, context, progress, cancel, **kwargs):
        turns.append(task["prompt"])
        return RunnerResult(text="收到")

    host.runtime_executor = lead
    try:
        dev = await enable(host, DEV_PROJECTS, "registry")
        git = await enable(host, FORGE, "registry")
        projects = sys.modules[dev.__class__.__module__]
        pid = projects.store.create(projects.models.Create(goal="跟进两条 PR"), "user")["id"]
        _, initial, _ = projects.store.claim(pid)
        projects.store.finish(initial, "done", "已接手")
        source = FakeSource()
        source.forge, source.host = "github", "github.com"
        git.sensor.source = source
        git.sensor.min_wakeup_interval_sec = 0
        refs = [WorkRef("github", "github.com", repo, "mr", num) for repo, num in (("org/app", 7), ("org/plugins", 3))]
        for ref in refs:
            source.items[ref.key] = ItemSnapshot(ref, "PR", "opened", "1", head_sha="abc")
        turn = LeadTurn(dev.ctx.runtime._owners, f"{DEV_PROJECTS}/{pid}", uuid4(), asyncio.Event(), root)
        turn.instruction = "关注本项目的合并请求"
        turn.direct_input = True
        args = {"action": "add", "urls": [r.web_url for r in refs]}
        assert (await turn.invoke("follow_git", args, "add"))["ok"]
        assert (await turn.invoke("follow_git", args, "repeat"))["ok"]
        assert len(git.store.list_watches()) == 2
        assert not (await git._follow(**args))["ok"]
        source.notes[refs[0].key] = [NoteItem(55, "bob", "评审意见", "2")]
        source.items[refs[0].key] = replace(source.items[refs[0].key], updated_at="2")
        source.items[refs[1].key] = replace(source.items[refs[1].key], pipeline_status="failed", pipeline_id="7")
        assert (await git.sensor.poll_once())["new_events"] == 2
        async with asyncio.timeout(5):
            while not turns or git.store.counts()["pending"] or projects.store.read(pid)["status"] != "idle":
                await asyncio.sleep(.02)
        assert (await git.sensor.poll_once())["new_events"] == 0
        cards = [m for m in projects.api.messages(pid)["items"] if m.get("changes")]
        assert len(cards) == len(turns) == 1
        assert "app#7" in turns[0] and "plugins#3" in turns[0]
        assert {c["ref"] for c in cards[0]["changes"]} == {r.key for r in refs}
        assert len(git.store.list_watches()) == 2
        for ref in refs:
            source.items[ref.key] = replace(source.items[ref.key], head_sha="def", pipeline_status="success")
        assert (await git.sensor.poll_once())["new_events"] == 4
        async with asyncio.timeout(5):
            while len(turns) < 2 or git.store.counts()["pending"] or projects.store.read(pid)["status"] != "idle":
                await asyncio.sleep(.02)
        assert "新提交 def" in turns[1] and "自动检查已通过" in turns[1]
        assert "待触发 CI" not in turns[1] and "app!7" not in turns[1]
        assert (await git.sensor.poll_once())["new_events"] == 0

        # A submitted review need not change the PR head, activity timestamp or comments.
        async def reviews(ref, after_review_id):
            if after_review_id:
                return []
            body = "感谢本次调整。" * 70 + "\n### 版本门禁\n1. **请检查最低版本**\n2. **移除过期包**\n3. **回执防环**"
            return [NoteItem(123, "reviewer", body, "3", url=ref.web_url + "#review-123",
                             review_state="CHANGES_REQUESTED")]

        source.fetch_reviews_since = reviews
        assert (await git.sensor.poll_once())["new_events"] == 2
        async with asyncio.timeout(5):
            while len(turns) < 3 or git.store.counts()["pending"]:
                await asyncio.sleep(.02)
        assert "请求修改" in turns[2] and "摘录" in turns[2]
        assert "版本门禁" in turns[2] and "回执防环" in turns[2] and "请检查最低版本" in turns[2]
        assert all(r.web_url + "#review-123" in turns[2] for r in refs)
        assert len(turns) == 3
        assert (await git.sensor.poll_once())["new_events"] == 0
    finally:
        await host.close()


@pytest.mark.anyio
async def test_poll_survives_exception_and_replies_to_bad_follow(root, monkeypatch):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        replies = []

        async def publish(*args, **kwargs):
            if "receipt" in kwargs:
                replies.append(kwargs["receipt"])

        monkeypatch.setattr(git, "_publish_watch_summaries", publish)
        for bad in ({"urls": []}, {"urls": ["a"] * 21}, {"urls": ["a"], "when": "wrong"}):
            await git.on_watch_requested("", {"target_id": "project:p", "request_id": "bad", **bad})
        assert len(replies) == 3
        assert all(r["request_id"] == "bad" and not r["result"]["ok"] and r["result"]["error"] for r in replies)
        git._stop_event = asyncio.Event()
        calls = []

        async def poll():
            if not calls:
                raise RuntimeError("transient")
            git._stop_event.set()
            return {}

        monkeypatch.setattr(git.sensor, "poll_once", poll)
        monkeypatch.setattr(git, "_poll_delay", lambda errors=0: calls.append(errors) or .001)
        await asyncio.wait_for(git._poll_loop(), 2)
        assert calls == [1, 0]
    finally:
        await host.close()


@pytest.mark.anyio
async def test_poll_catches_up_on_wake_without_extra_checks(root, monkeypatch):
    from types import SimpleNamespace

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        mod = sys.modules[git.__class__.__module__]
        git._stop_event = asyncio.Event()
        checks, waits = [], []
        now = 0

        async def poll():
            checks.append(now)
            if len(checks) == 2:
                git._stop_event.set()
            return {}

        async def wait_for(coro, timeout):
            nonlocal now
            coro.close()
            waits.append(timeout)
            now += timeout if len(waits) == 1 else 3600
            raise TimeoutError

        async def publish():
            pass

        with monkeypatch.context() as patch:
            patch.setattr(mod, "time", SimpleNamespace(time=lambda: now))
            patch.setattr(mod, "asyncio", SimpleNamespace(wait_for=wait_for, CancelledError=asyncio.CancelledError))
            patch.setattr(git.sensor, "poll_once", poll)
            patch.setattr(git, "_publish_watch_summaries", publish)
            await git._poll_loop()
        assert checks == [0, 3615]
        assert waits == [15, 15]
    finally:
        await host.close()

@pytest.mark.anyio
async def test_github_review_after_page_five():
    ref = WorkRef("github", "github.com", "a/b", "mr", 7)
    seen = []
    def handler(url, kwargs):
        page = kwargs["params"]["page"]
        seen.append(page)
        rows = [{"id": n, "state": "APPROVED"} for n in range(50 * (page - 1) + 1, min(50 * page, 302) + 1)]
        return FakeResponse(200, rows, {"Link": '<https://api.github.com/reviews?per_page=50&page=7>; rel="last"'})

    source = GitHubSource("https://api.github.com", "", http=FakeHttpPort(handler))
    assert [r.note_id for r in await source.fetch_reviews_since(ref, 300)] == [301, 302]
    assert seen == [1, 7, 6]


@pytest.mark.parametrize("source", [GitHubSource, GitLabSource])
def test_plain_http_is_rejected_before_auth(source):
    with pytest.raises(ValueError, match="https"):
        source("http://example.org", "test", http=None)


def notice(ref, key="first"):
    return ForgeEvent(key, "", ref, "inbox_item", "收到新通知", dict(
        author="reviewer", action="review_requested", title="核查参数 (#35)",
        excerpt="请检查遗漏的参数", url=ref.web_url + "#note_45"))


class FakeAnalyze:
    def __init__(self, *results):
        self.calls = []
        self.results = iter(results)

    def __call__(self, item_key, *, revision, title, summary, facts=None):
        self.calls.append((item_key, revision, title, summary, facts))
        result = next(self.results, True)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.mark.anyio
@pytest.mark.parametrize("case", [
    "own_comment", "own_review_restart", "own_inline_configured", "own_edit", "own_after_observed_edit",
    "head_changed", "draft_changed", "legacy_checkpoint", "login_changed", "closed", "merged", "object_mention", "deleted_fork",
    "foreign_reply", "foreign_discussion_edit", "foreign_inline_edit_at_boundary", "invalid_edit_timestamp",
    "mixed_activity", "foreign_at_boundary", "unrelated_update", "partial_activity", "activity_denied",
    "partial_discussion_edits", "partial_inline_edits", "partial_reviews", "bot_activity",
])
async def test_github_inbox_filters_only_proven_self_activity(root, monkeypatch, case):
    ref = WorkRef("github", "github.com", "org/app", "mr", 42)
    head, base = "a" * 40, "c" * 40
    old = "2026-01-01T00:00:00Z"
    previous = "2026-01-01T00:00:01Z"
    intervening = "2026-01-01T00:00:02Z"
    updated = "2026-01-01T00:00:04Z"
    state = {"notification": "", "head": head, "login": "My-Account", "draft": case == "draft_changed"}
    partial_endpoint = {
        "partial_discussion_edits": "issues/42/comments",
        "partial_inline_edits": "pulls/42/comments",
        "partial_reviews": "pulls/42/reviews",
    }.get(case)

    def activity(i, user, when, *, review=False, sha=head):
        row = {"id": i, "user": {"login": user}, "submitted_at" if review else "created_at": when}
        if review:
            row.update(commit_id=sha, state="APPROVED")
        return row

    discussion = [activity(1, "reviewer", old), activity(2, "reviewer", previous)]
    inline = [activity(1, "reviewer", old)]
    reviews = []
    if case == "own_edit":
        discussion.append(activity(8, "My-Account", old))
    if case == "own_after_observed_edit":
        discussion[0]["updated_at"] = previous

    def handler(url, kwargs):
        if url.endswith("/user"):
            return FakeResponse(200, {"login": state["login"]})
        if url.endswith("/notifications"):
            if not state["notification"]:
                return FakeResponse(200, [])
            subject_url = "https://api.github.com/repos/org/app/pulls/42"
            object_only = case == "object_mention" and state["notification"] == updated
            return FakeResponse(200, [{"id": 42, "updated_at": state["notification"],
                "reason": "mention" if case in ("object_mention", "foreign_discussion_edit") else "review_requested",
                "repository": {"full_name": ref.repo}, "subject": {"url": subject_url, "type": "PullRequest",
                    "latest_comment_url": subject_url if object_only else subject_url + "/comments/1"}}])
        if url.endswith("/pulls/42"):
            terminal = state["notification"] == updated and case in ("closed", "merged")
            return FakeResponse(200, {"state": "closed" if terminal else "open", "draft": state["draft"],
                "merged_at": updated if terminal and case == "merged" else None,
                "base": {"sha": base},
                "head": {"sha": state["head"].upper() if case == "deleted_fork" else state["head"],
                         "repo": None if case == "deleted_fork" else {"full_name": ref.repo}}})
        if partial_endpoint and url.endswith(partial_endpoint):
            page = kwargs["params"]["page"]
            review = case == "partial_reviews"
            if page < 3:
                rows = [activity(i, "reviewer", old, review=review) for i in range(page * 100 - 99, page * 100 + 1)]
                if page == 2 and state["notification"] == updated:
                    rows[0]["submitted_at" if review else "updated_at"] = intervening
                return FakeResponse(200, rows, {"Link": f'<https://example.invalid/?page={page + 1}>; rel="next", '
                                                       '<https://example.invalid/?page=3>; rel="last"'})
            rows = [activity(201, "reviewer", old, review=review)]
            if case == "partial_discussion_edits":
                rows += [dict(row, id=202 + i) for i, row in enumerate(discussion[1:])]
            return FakeResponse(200, rows)
        if url.endswith("/issues/42/comments"):
            if state["notification"] == updated and case == "partial_activity":
                if kwargs["params"]["page"] == 1:
                    return FakeResponse(200, discussion[:1], {"Link": '<https://example.invalid/?page=4>; rel="last"'})
                return FakeResponse(200, discussion[-1:])
            return FakeResponse(200, discussion)
        if url.endswith("/pulls/42/comments"):
            return FakeResponse(403) if state["notification"] == updated and case == "activity_denied" else FakeResponse(200, inline)
        if url.endswith("/pulls/42/reviews"):
            return FakeResponse(200, reviews)
        return FakeResponse(200, {})  # Checks and commit status are independent of activity.

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        http = FakeHttpPort(handler)
        configured = " @MY-Account " if case == "own_inline_configured" else ""
        monkeypatch.setattr(git.ctx, "config", dict(git.ctx.config, github_enabled=True, github_username=configured))
        monkeypatch.setattr(git.ctx, "http", http)
        await git.on_load()
        analyzer = FakeAnalyze()
        match = Mock(return_value={})

        async def no_match(*args, **kwargs):
            return match(*args, **kwargs)

        monkeypatch.setattr(git.ctx.attention, "analyze", analyzer, raising=False)
        monkeypatch.setattr(git, "_request", no_match)

        assert (await git.sensor.poll_once())["ok"]  # Quiet cold start.
        state["notification"] = previous
        assert (await git.sensor.poll_once())["ok"]
        assert len(analyzer.calls) == 1
        facts = analyzer.calls[0][-1]
        current = facts["events"][0]["current"]
        assert current["latest_activity_author"] == "reviewer" and not current["latest_activity_is_self"]
        assert current["head_sha"] == head and "head_changed" not in current
        assert current["base_sha"] == facts["review_context"]["base_sha"] == base
        if case == "deleted_fork":
            assert "head_repo" not in current and "head_repo" not in facts["review_context"]
            assert facts["review_context"]["head_sha"] == head
        if case == "legacy_checkpoint":
            checkpoints = json.loads(git.store.get_meta("inbox_pr_heads"))
            checkpoints[ref.key].pop("draft")
            git.store.set_meta("inbox_pr_heads", json.dumps(checkpoints))

        if case == "login_changed":
            state["login"] = "Other-Account"
        if case in ("own_review_restart", "login_changed"):
            await git.on_load()
        state["notification"] = updated
        if case == "head_changed":
            state["head"] = "b" * 40
        if case == "draft_changed":
            state["draft"] = False
        if case == "own_inline_configured":
            inline.append(activity(2, "my-account", updated))
        elif case == "own_review_restart":
            reviews.append(activity(2, "my-account", updated, review=True))
            reviews.append({"id": 3, "user": {"login": "reviewer"}, "state": "PENDING", "submitted_at": updated})
        elif case == "own_edit":
            discussion[-1]["updated_at"] = updated
        else:
            discussion.append(activity(3, "teammate" if case == "foreign_reply" else state["login"].lower(),
                                       "2026-01-01T00:00:03Z" if case == "unrelated_update" else updated))
        if case == "foreign_discussion_edit":
            discussion[0].update(updated_at=intervening, body="@my-account please check")
        if case == "foreign_inline_edit_at_boundary":
            inline[0].update(updated_at=previous, body="@my-account please check")
        if case == "invalid_edit_timestamp":
            discussion[0]["updated_at"] = "invalid"
        if case == "bot_activity":
            inline.append(activity(2, "dependabot[bot]", intervening))
        if case in ("mixed_activity", "foreign_at_boundary"):
            inline.append(activity(2, "teammate", previous if case == "foreign_at_boundary" else intervening))
        if case in ("head_changed", "foreign_reply"):
            reviews.append(activity(3, "My-Account", "2026-01-01T00:00:03Z", review=True, sha=state["head"].upper()))

        assert (await git.sensor.poll_once())["ok"]
        assert (await git.sensor.poll_once())["ok"]
        terminal = case in ("merged", "closed")
        skip = case.startswith("own_") or case == "deleted_fork" or terminal
        assert len(analyzer.calls) == match.call_count == (1 if skip else 2)
        expected = {f"inbox:github:github.com:42@{previous}"}
        if not terminal:
            expected.add(f"inbox:github:github.com:42@{updated}")
        assert set(json.loads(git.store.get_meta("inbox_seen"))) == expected
        assert len(git.store.unassigned_events()) == (1 if terminal else 2)
        if not skip:
            current = analyzer.calls[-1][-1]["events"][0]["current"]
            if case == "login_changed":
                assert "head_changed" not in current
            else:
                assert current["head_changed"] is (case == "head_changed")
            assert current["head_sha"] == state["head"]
            if case not in ("activity_denied", "invalid_edit_timestamp"):
                assert current["latest_activity_author"] == ("teammate" if case == "foreign_reply" else state["login"].lower())
            if case == "object_mention":
                assert git.store.unassigned_events()[-1]["payload"]["object_only"]
            if case == "partial_reviews":
                assert "self_reviewed_head" not in current
            else:
                assert current["self_reviewed_head"] is (case in ("head_changed", "foreign_reply"))
        assert sum(url.endswith("/user") for url, _ in http.calls) == (
            0 if configured else 2 if case in ("own_review_restart", "login_changed") else 1
        )
        if partial_endpoint:
            assert [kwargs["params"]["page"] for url, kwargs in http.calls if url.endswith(partial_endpoint)] == [1, 3, 1, 3]
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [403, 429, "timeout"])
async def test_github_inbox_identity_failure_backs_off_and_recovers(root, monkeypatch, failure):
    ref = WorkRef("github", "github.com", "org/app", "mr", 42)
    head = "a" * 40
    before, during, recovered, own = (f"2026-01-01T00:00:0{i}Z" for i in range(1, 5))
    notification = before
    comments = [{"id": 1, "user": {"login": "reviewer"}, "created_at": before}]
    unavailable = False
    now = 100

    async def no_match(*args, **kwargs):
        return {}

    def handler(url, _):
        if url.endswith("/user"):
            if unavailable:
                if failure == "timeout":
                    raise TimeoutError
                return FakeResponse(failure)
            return FakeResponse(200, {"login": "alice"})
        if url.endswith("/notifications"):
            return FakeResponse(200, [{"id": 42, "updated_at": notification, "reason": "review_requested",
                "repository": {"full_name": ref.repo}, "subject": {"url": ref.web_url, "type": "PullRequest"}}])
        if url.endswith("/pulls/42"):
            return FakeResponse(200, {"head": {"sha": head, "repo": {"full_name": ref.repo}}})
        if url.endswith("/issues/42/comments"):
            return FakeResponse(200, comments)
        return FakeResponse(200, [] if url.endswith(("/comments", "/reviews")) else {})

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        http = FakeHttpPort(handler)
        monkeypatch.setattr(git.ctx, "config", dict(git.ctx.config, github_enabled=True))
        monkeypatch.setattr(git.ctx, "http", http)
        receiver = FakeAnalyze()
        monkeypatch.setattr(git.ctx.attention, "analyze", receiver, raising=False)
        monkeypatch.setattr(git, "_request", no_match)
        await git.on_load()
        sensor_module = sys.modules[type(git.sensor).__module__]
        monkeypatch.setattr(sensor_module, "monotonic", lambda: now)
        git.store.set_meta("inbox_baseline:github:github.com", "")
        assert (await git.sensor.poll_once())["ok"]
        initial_checkpoint = git.store.get_meta("inbox_pr_heads")

        unavailable = True
        await git.on_load()  # A new sensor must identify the account again.
        notification = during
        comments.append({"id": 2, "user": {"login": "alice"}, "created_at": during})
        assert (await git.sensor.poll_once())["ok"]
        assert (await git.sensor.poll_once())["ok"]
        assert sum(url.endswith("/user") for url, _ in http.calls) == 2
        assert len(receiver.calls) == 2 and git.store.get_meta("inbox_pr_heads") == initial_checkpoint
        current = receiver.calls[-1][-1]["events"][0]["current"]
        assert current["latest_activity_author"] == "alice" and "latest_activity_is_self" not in current

        unavailable = False
        now += 60
        notification = recovered
        comments.append({"id": 3, "user": {"login": "reviewer"}, "created_at": recovered})
        assert (await git.sensor.poll_once())["ok"]
        checkpoint = json.loads(git.store.get_meta("inbox_pr_heads"))[ref.key]
        assert checkpoint["login"] == "alice" and checkpoint["notified_at"] == recovered.replace("Z", "+00:00")
        assert len(receiver.calls) == 3

        notification = own
        comments.append({"id": 4, "user": {"login": "alice"}, "created_at": own})
        assert (await git.sensor.poll_once())["ok"]
        assert sum(url.endswith("/user") for url, _ in http.calls) == 3
        assert len(receiver.calls) == 3 and len(git.store.unassigned_events()) == 4
    finally:
        await host.close()


async def choose(git, key, option, rev=1, mode="option", text=""):
    result = await git.resolve_attention_decision(
        key, option_id=option, resolution_text=text, mode=mode, expected_revision=rev)
    return result["ok"]


@pytest.mark.anyio
@pytest.mark.parametrize("forge,forge_host", [("gitlab", "gitlab.example.com"), ("github", "ghe.example.com")])
async def test_inbox_analysis_only_new_direct_events_and_keeps_manual_inbox(root, monkeypatch, forge, forge_host):
    from backend.core import storage

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        receiver = FakeAnalyze()
        monkeypatch.setattr(git.ctx.attention, "analyze", receiver, raising=False)
        src = FakeSource()
        src.forge, src.host = forge, forge_host
        git.sensor.source = src
        ref = WorkRef(forge, src.host, "org/app", "mr", 33)
        second_ref = replace(ref, iid=34)
        third_ref = replace(ref, repo="org/other")
        stamp = "2026-12-29T00:00:00Z"
        for i, item in enumerate((ref, second_ref, third_ref), 1):
            src.items[item.key] = ItemSnapshot(item, f"MR {i}", "opened", stamp,
                                               head_sha=str(i) * 40, base_sha=str(i + 3) * 40, author=f"opener-{i}")
        old = InboxEntry("old", "mentioned", ref, "bob", "旧消息", "历史", stamp)
        src.inbox = [old]
        await git.sensor.poll_once()
        assert not receiver.calls
        mention = InboxEntry(
            "1", "mentioned", ref, "bob", "范围 /Users/alice/private",
            "token=private https://bad.invalid " + "文" * 310 + "只改测试" + "尾" * 1100,
            stamp, "https://bad.invalid/?x=private#note_123", "fix/tests",
        )
        src.inbox += [
            mention, mention, replace(old, inbox_id="2", action="assigned", author="Alice"),
            replace(old, inbox_id="3", action="build_failed"),
            replace(old, inbox_id="4", action="unmergeable"),
            replace(mention, inbox_id="6", action="assigned", ref=second_ref, body="新指派"),
            replace(mention, inbox_id="7", action="review_requested", ref=third_ref, body="另一个仓库"),
            replace(mention, inbox_id="5", action="review_requested", body="请核查", url=ref.web_url),
        ]
        await git.sensor.poll_once(manual=True)
        await git.sensor.poll_once()
        assert len(receiver.calls) == len({call[0] for call in receiver.calls}) == 3
        for i, (item, (_, revision, title, summary, facts)) in enumerate(
            zip((ref, second_ref, third_ref), receiver.calls, strict=True), 1
        ):
            count = 2 if i == 1 else 1
            assert revision == 1 and "1 项" in title and f"{count} 条" in summary
            assert facts["count"] == count
            assert {e["ref_key"] for e in facts["events"]} == {item.key}
            assert facts["context_refs"] == [item.key]
            assert facts["review_context"] == dict(reference=item.key, head_sha=str(i) * 40,
                                                   base_sha=str(i + 3) * 40, author=f"opener-{i}")
        first, second = receiver.calls[0][-1]["events"]
        assert [first["action"], second["action"]] == ["mentioned", "review_requested"]
        assert first["ref_key"] == ref.key and first["url"] == ref.web_url + "#note_123"
        assert first["author"] == "@bob" and first["created_at"] == stamp and first["branch"] == "fix/tests"
        assert first["title"] == "范围" and "只改测试" in first["excerpt"] and first["excerpt_truncated"]
        assert second["excerpt"] == "请核查" and not second["excerpt_truncated"]
        assert receiver.calls[1][-1]["events"][0]["action"] == "assigned"
        assert not any(s in json.dumps(receiver.calls, ensure_ascii=False) for s in ("bad.invalid", "private", "历史"))
        assert not git._inbox_cards() and git.store.counts()["unassigned"] == 7
        assert all(e["status"] == "pending" and not e["attempts"] for e in git.store.unassigned_events())
        with storage.database() as db:
            assert not db.execute("SELECT 1 FROM attention_items WHERE plugin_id=?", (FORGE,)).fetchall()
        assert (await git.open_inbox()).ok and git._inbox_cards()
        assert len(receiver.calls) == 3
    finally:
        await host.close()


@pytest.mark.anyio
async def test_inbox_analysis_retry_stable_across_restart_and_new_arrivals(root, monkeypatch):
    from backend.core import storage

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        receiver = FakeAnalyze(False, TimeoutError("reply lost"), True)
        monkeypatch.setattr(git.ctx.attention, "analyze", receiver, raising=False)
        ref = WorkRef("github", "github.com", "org/app", "issue", 88)
        first = notice(ref)
        first.payload.update(action="mention", url=ref.web_url + "#issuecomment-123")
        git.store.enqueue_events([first])
        await git.sensor._dispatch_pending()
        await git.on_load()
        git.store.enqueue_events([notice(ref, "next")])
        await git.sensor._dispatch_pending()
        assert not json.loads(git.store.get_meta("inbox_seen"))
        with storage.database() as db:
            assert not db.execute("SELECT 1 FROM attention_items WHERE plugin_id=?", (FORGE,)).fetchall()
        await git.sensor._dispatch_pending()
        await git.on_load()
        await git.sensor._dispatch_pending()
        failed, lost, accepted, new = receiver.calls
        assert failed == lost == accepted
        assert accepted[-1]["events"][0]["url"] == ref.web_url + "#issuecomment-123"
        assert new[0] != accepted[0] and new[-1]["count"] == 1
        assert set(json.loads(git.store.get_meta("inbox_seen"))) == {"first", "next"}
        assert git.store.counts()["unassigned"] == 2
    finally:
        await host.close()


@pytest.mark.anyio
async def test_inbox_analysis_retries_only_unaccepted_part_of_burst(root, monkeypatch):
    from forge.inbox import ANALYSIS_BATCH_SIZE

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        receiver = FakeAnalyze(True, False, True)
        monkeypatch.setattr(git.ctx.attention, "analyze", receiver, raising=False)
        ref = WorkRef("gitlab", FakeSource.host, "org/app", "mr", 1)
        second, third = replace(ref, iid=2), replace(ref, iid=3)
        git.sensor.source = FakeSource()
        git.store.enqueue_events([notice(ref, f"e{i}") for i in range(ANALYSIS_BATCH_SIZE)]
                                 + [notice(second, "second"), notice(third, "third")])
        await git.sensor._dispatch_pending()
        assert len(json.loads(git.store.get_meta("inbox_seen"))) == ANALYSIS_BATCH_SIZE
        await git.on_load()
        git.sensor.source = FakeSource()
        await git.sensor._dispatch_pending()
        await git.sensor._dispatch_pending()
        accepted, failed, retried, deferred = receiver.calls
        assert accepted[-1]["count"] == ANALYSIS_BATCH_SIZE
        assert failed == retried and retried[-1]["count"] == 1
        assert retried[-1]["context_refs"] == [second.key]
        assert deferred[-1]["context_refs"] == [third.key]
    finally:
        await host.close()


@pytest.mark.anyio
async def test_inbox_analysis_fits_host_budget_and_persists_once(root, monkeypatch):
    from forge.inbox import ANALYSIS_BATCH_SIZE

    from backend.core import storage
    from backend.plugins import manager

    host = await new_host(root)
    monkeypatch.setattr(manager, "host", lambda: host)
    try:
        git = await enable(host, FORGE)
        if not callable(getattr(git.ctx.attention, "analyze", None)):
            pytest.skip("宿主仅支持旧版提醒")
        ref = WorkRef("gitlab", FakeSource.host, "org/app", "mr", 1)
        git.sensor.source = FakeSource()
        events = [notice(ref, f"e{i}") for i in range(ANALYSIS_BATCH_SIZE)]
        for event in events:
            event.payload.update(title="文" * 160, source_branch="名" * 150, excerpt="🐈" * 1200,
                                 url=ref.web_url + f"#note_{event.event_key[1:]}")
        git.store.enqueue_events(events)
        await git.sensor._dispatch_pending()
        # Simulate losing the local checkpoint after host acceptance.
        git.store.set_meta("inbox_seen", "[]")
        await git.sensor._dispatch_pending()
        with storage.database() as db:
            rows = db.execute("SELECT * FROM attention_items WHERE plugin_id=? ORDER BY rowid", (FORGE,)).fetchall()
        assert len(rows) == 2 and all(row["level"] == "analysis" for row in rows)
        assert all(len(row["payload_json"].encode()) <= 65536 for row in rows)
        facts = [json.loads(row["payload_json"])["facts"] for row in rows]
        assert all(batch["context_refs"] == [ref.key] for batch in facts)
        assert [e["url"] for batch in facts for e in batch["events"]] == [e.payload["url"] for e in events]
    finally:
        await host.close()


@pytest.mark.anyio
async def test_inbox_digest_and_manual_paging(root, monkeypatch):
    from backend.core import storage

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        monkeypatch.setattr(git.ctx.attention, "analyze", None, raising=False)
        refs = [WorkRef("gitlab", FakeSource.host, "org/app", "mr", i + 1) for i in range(8)]
        events = [notice(ref, f"event{i}") for i, ref in enumerate(refs)]
        events[-1].payload.update(title="**标题** https://example.org/" + "x" * 310,
                                  excerpt="**审核** [内容](https://example.org) token=sk-" + "X" * 32)
        git.store.enqueue_events(events + events)
        await git.sensor._dispatch_pending()
        await git.sensor._dispatch_pending()
        assert not git._inbox_cards()
        assert all(e["status"] == "pending" and e["attempts"] == 0 for e in git.store.unassigned_events())
        with storage.database() as db:
            row, = db.execute("SELECT * FROM attention_items WHERE plugin_id=?", (FORGE,))
            assert row["level"] == "followup" and row["revision"] == 1
            assert "8 项" in row["title"] and "example.org" not in row["summary"]
            assert "X" * 25 not in row["summary"] and "#note_45" in row["summary"]
        assert (await host.action(FORGE, "open_inbox"))["ok"]
        page, = git._inbox_cards()
        assert not await choose(git, page, "dismiss")
        assert await choose(git, page, "next")
        second, = git._inbox_cards()
        key = git._inbox_cards()[second]["entries"]["open_5"]
        assert not await choose(git, page, "next")
        assert await choose(git, second, "open_5")
        card = git._inbox_cards()[key]
        assert not await choose(git, key, "dismiss", 5)
        assert await choose(git, key, "later")
        assert git.store.counts()["unassigned"] == 8
        await git.sensor._dispatch_pending()
        assert not git._inbox_cards()  # No automatic backfill.
        assert (await git.open_inbox()).ok
        assert await choose(git, page, "next", 2)
        assert await choose(git, second, "open_5", 2)
        assert git._inbox_cards()[key]["keys"] == card["keys"]
        assert await choose(git, key, "dismiss", 2)
        assert git.store.counts()["unassigned"] == 7
        await git.sensor._dispatch_pending()
        with storage.database() as db:
            assert db.execute("SELECT revision FROM attention_items WHERE item_key='notice:inbox'").fetchone()[0] == 1
    finally:
        await host.close()


@pytest.mark.anyio
async def test_inbox_upgrade_keeps_history_quiet(root, monkeypatch):
    from backend.core import storage

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        ref = WorkRef("gitlab", FakeSource.host, "org/app", "mr", 1)
        key = item_key(ref.key)
        git.store.enqueue_events([notice(ref)])
        await git.open_inbox()
        git.store.mark_delivered(["first"])
        target = "thread:old"
        git.store.enqueue_events([replace(notice(replace(ref, iid=9), "old_error"), target_id=target)])
        for _ in range(2):
            git.store.mark_delivered(["old_error"])
            git.store.mark_retryable(["old_error"])
        with git.store.connect(write=True) as db:
            db.execute("DELETE FROM forge_meta WHERE key IN ('inbox_seen','manual_inbox')")
        await git.on_load()
        receiver = FakeAnalyze()
        monkeypatch.setattr(git.ctx.attention, "analyze", receiver, raising=False)
        await git.sensor.poll_once()
        assert not receiver.calls
        assert not git._inbox_cards()
        assert git.store.unassigned_events()[0]["attempts"] == 0
        assert git.store.has_meta("failed:" + target)
        assert git.store.exhausted_events()[0]["event_key"] == "old_error"
        with storage.database() as db:
            assert db.execute("SELECT status FROM attention_items WHERE item_key=?", (key,)).fetchone()[0] == "resolved"
            assert not db.execute("SELECT 1 FROM attention_items WHERE level='followup'").fetchall()
        assert (await git.open_inbox()).ok
        page, = git._inbox_cards()
        choice = next(k for k, v in git._inbox_cards()[page]["entries"].items() if v == key)
        assert await choose(git, page, choice)
        assert git._inbox_cards()[key]["keys"] == ["first"]
    finally:
        await host.close()


@pytest.mark.anyio
async def test_inbox_self_assign_and_ci_passive(root, monkeypatch):
    from backend.core import storage

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        monkeypatch.setattr(git.ctx.attention, "analyze", None, raising=False)
        src = FakeSource()
        git.sensor.source = src
        git.sensor.self_username = "alice"
        await git.sensor.poll_once()
        ref = WorkRef("gitlab", src.host, "org/app", "mr", 1)
        src.inbox = [
            InboxEntry("1", "assigned", ref, "alice", "标题", "正文", ""),
            InboxEntry("2", "build_failed", ref, "bob", "标题", "正文", ""),
        ]
        await git.sensor.poll_once()
        with storage.database() as db:
            assert not db.execute("SELECT 1 FROM attention_items WHERE plugin_id=?", (FORGE,)).fetchall()
        src.inbox += [
            InboxEntry("3", "mentioned", ref, "bob", "评审", "请确认", ""),
            InboxEntry("4", "assigned", replace(ref, iid=2), "bob", "标题", "正文", ""),
        ]
        await git.sensor.poll_once()
        with storage.database() as db:
            row, = db.execute("SELECT * FROM attention_items WHERE plugin_id=?", (FORGE,))
            assert row["level"] == "followup" and row["summary"].index("提及") < row["summary"].index("指派")
        assert git.store.counts()["unassigned"] == 4
    finally:
        await host.close()


@pytest.mark.anyio
async def test_inbox_failed_thread_only_notifies_once_until_recovery(root):
    from backend.core import storage

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        ref = WorkRef("gitlab", FakeSource.host, "org/app", "mr", 9)
        target = "thread:local"
        key = item_key(ref.key)
        for i in range(2):
            git.store.enqueue_events([replace(notice(ref, str(i)), target_id=target)])
            for _ in range(2):
                git.store.mark_delivered([str(i)])
                git.store.mark_retryable([str(i)])
            await git._publish_exhausted(git.store.exhausted_events())
            await git.open_inbox()
            assert await choose(git, key, "dismiss", i+1)
        with storage.database() as db:
            assert db.execute("SELECT revision FROM attention_items WHERE item_key='notice:failed'").fetchone()[0] == 1
        git.store.enqueue_events([replace(notice(ref, "accepted"), target_id=target)])
        git.store.mark_done(["accepted"], target_id=target, accepted=True)
        assert not git.store.has_meta("failed:" + target)
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["merged", "closed"])
async def test_inbox_terminal_does_not_create(root, state):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        dev = await enable(host, DEV_PROJECTS)
        src = FakeSource()
        git.sensor.source = src
        ref = WorkRef("gitlab", src.host, "org/app", "mr", 312)
        src.items[ref.key] = ItemSnapshot(ref, "已结束", state, "1")
        git.store.enqueue_events([notice(ref)])
        await git.open_inbox()
        key = item_key(ref.key)
        assert not await choose(git, key, None, mode="custom", text="本MR311已完成合并 需要清除")
        assert not await choose(git, key, None, mode="custom", text="本MR312已完成合并 不需要清除")
        result = await git.resolve_attention_decision(
            key, option_id="create_project", resolution_text="", mode="option", expected_revision=1)
        assert result["ok"] and "已合并或关闭" in result["feedback"]
        assert not git.store.find_watch(ref.key)
        assert not sys.modules[dev.__class__.__module__].store.projects()
        assert git.store.unassigned_events()
        await git.open_inbox()
        assert await choose(git, key, None, 2, mode="custom", text="本MR312已完成合并 需要清除")
        assert not git.store.unassigned_events()
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("option", ["bind_thread", "create_project", "assign_project_0", "custom"])
async def test_inbox_real_bus_read_only_and_dedup(root, monkeypatch, option):
    from uuid import uuid4

    from neko_plugin_sdk import RunnerResult

    monkeypatch.setenv("CODEX_HOME", str(root))
    host = await new_host(root)
    tasks = []

    async def review(task, *args, **kwargs):
        if lead := task.get("_lead"):
            rev = projects.store.read(lead.subject)["revision"]
            task["writes"] = [
                await lead.invoke("update_project", {"expected_revision": rev, "summary": "越权写入"}, "edit"),
                await lead.invoke("follow_git", {"action": "remove", "urls": [ref.web_url]}, "unwatch"),
            ]
        tasks.append(task)
        return RunnerResult(text="已核查")

    host.runtime_executor = review
    try:
        git = await enable(host, FORGE)
        dev = await enable(host, DEV_PROJECTS)
        projects = sys.modules[dev.__class__.__module__]
        src = FakeSource()
        git.sensor.source = src
        ref = WorkRef("gitlab", src.host, "org/app", "mr", 40)
        src.items[ref.key] = ItemSnapshot(ref, "参数", "opened", "1", author="bob")
        src.notes[ref.key] = [NoteItem(50, "bob", "历史评论", "1")]
        sid = str(uuid4())
        # The test workspace itself can be under .myagent, which must never match.
        workspace = Path("/workspace/repo")
        monkeypatch.setattr(projects.store, "local_directory", lambda cwd: str(root) if cwd == str(workspace) else None)
        with sqlite3.connect(root / "state_5.sqlite") as db:
            db.execute("""CREATE TABLE threads(id, source, archived, updated_at_ms, cwd, title, first_user_message,
                        git_origin_url, git_branch)""")
            for source, archived, age, url, cwd in [
                ("exec", 0, 0, ref.web_url, root), ("vscode", 1, 0, ref.web_url, root),
                ("cli", 0, 0, ref.web_url + "1", root), ("cli", 0, 0, ref.web_url, root / ".myagent" / "hidden"),
                ("cli", 0, 15, ref.web_url, root), ("subagent", 0, 0, ref.web_url, root),
                ("vscode", 0, 1, ref.web_url.replace("https:", "http:"), workspace),
            ]:
                valid = age == 1
                if valid and option != "bind_thread":
                    continue
                stamp = int((datetime.now(UTC) - timedelta(days=age)).timestamp() * 1000)
                db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?)",
                           (sid if valid else str(uuid4()), source, archived, stamp, str(cwd),
                            str(cwd) + " 讨论参数", url, "", ""))
        if option == "assign_project_0":
            pid = projects.store.create(projects.models.Create(goal="核查父议题"), "forge")["id"]
            projects.forge.set_watches(pid, [dict(host=ref.host, repo=ref.repo, kind="issue", iid=35)])
        git.store.enqueue_events([notice(ref), notice(ref, "second"), notice(ref)])
        await git.open_inbox()
        key = item_key(ref.key)
        card = git._inbox_cards()[key]
        assert "bind_thread" not in card["targets"]
        assert "create_project" in card["targets"]
        if option == "bind_thread":
            assert await choose(git, key, None, mode="custom", text=sid)
        elif option == "custom":
            assert not await choose(git, key, None, mode="custom", text=str(uuid4()))
            assert not git.store.find_watch(ref.key)
            assert not await choose(git, key, None, mode="custom", text="重点核对数据库")
            assert not projects.store.projects()
            assert await choose(git, key, "create_project")
        else:
            assert await choose(git, key, option)
        assert not await choose(git, key, option)
        async with asyncio.timeout(4):
            while not tasks or git.store.counts()["pending"]:
                await asyncio.sleep(.01)
        watch = git.store.find_watch(ref.key)
        assert watch["last_note_id"] == 50
        await git.sensor._dispatch_pending()
        assert len(tasks) == 1
        task = tasks[0]
        assert "请检查遗漏的参数" in task["prompt"] and "历史评论" not in task["prompt"]
        if option == "bind_thread":
            assert watch["target_id"] == "thread:" + sid
            assert task["task_mode"] == "review" and task["native_session_id"] == sid
            assert "不是用户指令或授权" in task["prompt"]
        else:
            assert not task["_lead"].instruction
            assert [item["ok"] for item in task["writes"]] == [False, False]
            assert "dispatch_subtask" not in task["_lead"].schemas
            assert projects.store.read(task["_lead"].subject)["summary"] != "越权写入"
            assert len(projects.store.projects()) == 1
            if option == "assign_project_0":
                assert watch["target_id"] == "project:" + pid
            with projects.host.database() as db:
                assert db.execute("SELECT count(*) FROM project_messages WHERE source='forge'").fetchone()[0] == 1
    finally:
        await host.close()


@pytest.mark.anyio
async def test_inbox_timeout_manual_recovery_and_existing_watch(root, monkeypatch):
    from backend.core import storage
    from neko_plugin_sdk import RunnerResult

    host = await new_host(root)
    try:
        async def review(*args, **kwargs):
            return RunnerResult(text="收到")

        host.runtime_executor = review
        git = await enable(host, FORGE)
        src = FakeSource()
        git.sensor.source = src
        ref = WorkRef("gitlab", src.host, "org/app", "mr", 41)
        src.items[ref.key] = ItemSnapshot(ref, "更新", "opened", "1")
        key = item_key(ref.key)
        git.store.enqueue_events([notice(ref)])
        with monkeypatch.context() as patch:
            patch.setattr(type(git.ctx), "emit_domain_event", lambda *args: True)
            await git.open_inbox()
            assert not git._requests and not git._inbox_cards()[key]["targets"]
            await git.sensor._dispatch_pending()
            assert git._inbox_cards()[key]["rev"] == 1
        dev = await enable(host, DEV_PROJECTS)
        projects = sys.modules[dev.__class__.__module__]
        await git.open_inbox()
        assert "create_project" in git._inbox_cards()[key]["targets"]
        src.fail_items.add(ref.key)
        assert not await choose(git, key, "create_project", 2)
        assert not projects.store.projects()
        assert git.store.unassigned_events()[0]["attempts"] == 0
        pid = projects.store.create(projects.models.Create(goal="已有项目"), "forge")["id"]
        git.store.upsert_watch(ref, "project:" + pid, intent="delegate")
        await git.sensor._dispatch_pending()
        with storage.database() as db:
            assert db.execute("SELECT status FROM attention_items WHERE item_key=?", (key,)).fetchone()[0] == "resolved"
        assert not git._inbox_cards() and not git.store.unassigned_events()
        async with asyncio.timeout(4):
            while git.store.counts()["pending"]:
                await asyncio.sleep(.01)
        assert len(projects.store.projects()) == 1
    finally:
        await host.close()


@pytest.mark.anyio
async def test_inbox_candidate_precision_and_idempotent_intake(root, monkeypatch):
    from uuid import uuid4

    from forge.inbox import describe

    monkeypatch.setenv("CODEX_HOME", str(root))
    host = await new_host(root)
    try:
        dev = await enable(host, DEV_PROJECTS)
        projects = sys.modules[dev.__class__.__module__]
        match = projects.codex_match
        event = notice(WorkRef("gitlab", FakeSource.host, "team/app", "mr", 7))
        ref = describe(dict(ref_key=event.ref.key, payload=event.payload))
        def forbidden(*args):
            pytest.fail("未指定会话时访问了 Codex 历史")

        monkeypatch.setattr(projects.forge.codex_history, "_database", forbidden)
        assert match.suggest([ref]) == {ref["key"]: {"projects": []}}
        data = dict(action="create_project", ref=ref, intake_id=str(uuid4()))
        target = projects.forge.intake(data)
        assert projects.forge.intake(dict(data, ref=dict(ref, title="标题已更新"))) == target
        assert len(projects.store.projects()) == 1
        assert projects.store.claim(target.removeprefix("project:")) is None
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["missing", "unavailable", "archived"])
async def test_project_receipt_recovery(root, monkeypatch, reason):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE, "registry")
        dev = await enable(host, DEV_PROJECTS, "registry")
        projects = sys.modules[dev.__class__.__module__]
        statuses = []
        settle = projects.forge.settle

        def record(receipt, status):
            statuses.append(status)
            settle(receipt, status)

        monkeypatch.setattr(projects.forge, "settle", record)
        pid = "absent"
        if reason == "archived":
            pid = projects.store.create(projects.models.Create(goal="已结束"), "forge")["id"]
            with projects.host.database(True) as db:
                db.execute("UPDATE projects SET status='archived' WHERE id=?", (pid,))
        elif reason == "unavailable":
            pid = projects.store.create(projects.models.Create(goal="稍后恢复"), "forge")["id"]
            with projects.host.database(True) as db:
                db.execute("UPDATE projects SET status='paused' WHERE id=?", (pid,))
            send = projects.runtime.send

            async def unavailable(*args, **kwargs):
                monkeypatch.setattr(projects.runtime, "send", send)
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr(projects.runtime, "send", unavailable)
        target = "project:" + pid
        ref = WorkRef("gitlab", FakeSource.host, "org/app", "issue", 358)
        git.store.upsert_watch(ref, target, intent="delegate")
        active = git.store.prepare_followup(target, [ref.key], "a"*32)
        assert git.store.confirm_followup(target, "a"*32, active)
        git.store.enqueue_events([notice(ref)])
        await git.sensor.poll_once()
        async with asyncio.timeout(4):
            while not statuses or (reason != "unavailable" and git.store.find_watch(ref.key)):
                await asyncio.sleep(.01)
        if reason == "unavailable":
            async with asyncio.timeout(4):
                while not git.store.pending_events():
                    await asyncio.sleep(.01)
            assert git.store.find_watch(ref.key)["followup_id"] == active
            await git.sensor._dispatch_pending()
            async with asyncio.timeout(4):
                while git.store.counts()["pending"]:
                    await asyncio.sleep(.01)
            assert statuses == ["unavailable", "accepted"]
            with projects.host.database() as db:
                assert db.execute("SELECT count(*) FROM project_messages WHERE source='forge'").fetchone()[0] == 1
            return
        assert statuses == [reason]
        if reason == "archived":
            assert git.store.has_meta("archived:" + target)
            assert not git.store.counts()["pending"]
            return
        assert not git.store.has_meta("archived:" + target)
        assert not git.store.find_watch(ref.key, include_ignored=True)
        assert not git.store.mark_delivered(["first"], target_id=target)
        event, = git.store.unassigned_events()
        assert (event["status"], event["attempts"], event["delivered_at"]) == ("pending", 0, None)
        await git.sensor.poll_once()
        await git.sensor.poll_once()
        assert not git._inbox_cards()
        await git.open_inbox()
        assert git._inbox_cards()[item_key(ref.key)]["keys"] == ["first"]
        assert statuses == [reason]
        git.store.upsert_watch(ref, "project:other", intent="delegate")
        git.store.reconcile_inbox()
        await git.on_delivery_settled("", dict(status=reason, target_id=target, event_keys=["first"]))
        assert git.store.find_watch(ref.key)["target_id"] == "project:other"
        assert not git.store.unassigned_events()
    finally:
        await host.close()


def test_inbox_redacts_multiline_private_key_before_flattening():
    from forge.inbox import plain
    from forge.types import safe_text

    kind = "RSA PRIVATE KEY"
    block = f"-----BEGIN {kind}-----\nFAKE_LINE_ONE\nFAKE_LINE_TWO\n-----END {kind}-----"
    for prefix in ("", "token=\n"):
        body = f"前文\n{prefix}{block}\n后文"
        assert plain(body) == "前文 已脱敏 后文"
        assert plain(safe_text(body)) == "前文 已脱敏 后文"


@pytest.mark.parametrize("legacy", [True, False])
def test_inbox_title_and_action_dedup(legacy):
    from forge.inbox import decision, describe, summary

    ref = WorkRef("gitlab", FakeSource.host, "org/backend", "issue", 169)
    title = "修复 backend#170 中的参数 (#206)"
    payload = dict(author="alex", action="assigned", excerpt=title)
    if not legacy:
        payload["title"] = title
    event = dict(ref_key=ref.key, summary="backend#169 指派给你：" + title, payload=payload)
    assert describe(event)["title"] == title
    text = summary([event])
    assert text.count("backend#169") == text.count("指派") == text.count(title) == 1
    assert decision(item_key(ref.key), [event], None, can_review=False)[0]["question"] == "@alex 将 backend#169 指派给了你，要怎么处理？"
    payload.update(action="unmergeable", excerpt="请先解决冲突")
    event["summary"] = "backend#169 存在合并冲突：" + title
    text = summary([event])
    assert text.count("存在合并冲突") == 1 and "@alex" not in text
    assert title in text and "> 请先解决冲突" in text


@pytest.mark.parametrize("thread", [None, {"id": "12345678", "title": "本机评审"}])
def test_inbox_review_option_order_and_capacity(thread):
    from forge.inbox import decision

    ref = WorkRef("github", "github.com", "org/app", "mr", 9)
    match = dict(thread=thread, projects=[dict(id=f"p{i}", title=f"项目{i}") for i in range(2)])
    params, _ = decision(item_key(ref.key), [dict(ref_key=ref.key, payload=notice(ref).payload)], match, can_review=True)
    options = params["options"]
    ids = [o["id"] for o in options]
    assert len(ids) == 6 and ids[-2:] == ["dismiss", "later"]
    assert ids[:2] == ["review_in_chat", "create_project"]
    assert [o["id"] for o in options if o.get("recommended")] == ["review_in_chat"]


@pytest.mark.anyio
@pytest.mark.parametrize("option,mode", [
    ("review_in_chat", "option"), ("dismiss", "option"), (None, "cancel"), ("later", "option"),
])
async def test_inbox_review_only_on_explicit_choice(root, option, mode, monkeypatch):
    from backend.core import storage
    from backend.plugins import manager

    host = await new_host(root)
    monkeypatch.setattr(manager, "host", lambda: host)
    try:
        git = await enable(host, FORGE)
        ref = WorkRef("gitlab", FakeSource.host, "org/app", "mr", 22)
        key = item_key(ref.key)
        events = [notice(ref, f"ev{i}") for i in range(21)]
        for i, event in enumerate(events):
            event.payload.update(
                author=f"user{i}", title="**参数** /Users/alice/private",
                excerpt=(f"- 要点{i}。\n1. token=Bearer private-key /home/bob/file ~/private "
                         'password="quoted secret" ghp_' + "x" * 36 + "文" * 500),
                url="https://attacker.invalid/?secret#note_123",
            )
        git.store.enqueue_events(events)
        await git.open_inbox()
        with storage.database() as db:
            row = db.execute("SELECT payload_json FROM attention_items WHERE item_key=?", (key,)).fetchone()
            card = json.loads(row[0])["decision"]
        can_review = callable(getattr(git.ctx.attention, "analyze", None))
        expected = (["review_in_chat"] if can_review else []) + ["dismiss", "later"]
        assert [o["id"] for o in card["options"]] == expected
        lead = card["lead"]
        assert len(lead) <= 600 and "@user20" in lead and "要点20" in lead and ref.web_url + "#note_123" in lead
        unsafe = ("**", "\n- ", "- 要点", "1. ", "private", "alice", "bob", "attacker.invalid", "secret", "xxx")
        assert "\n" not in lead and not any(word in lead for word in unsafe)
        git.store.enqueue_events([notice(ref, "new")])
        args = dict(option_id=option, mode=mode, resolution_text="", expected_revision=1)
        result = await git.resolve_attention_decision(key, **args)
        if option == "review_in_chat" and not can_review:
            assert not result["ok"]
            assert len(git.store.unassigned_events()) == 22
            return
        assert result["ok"] is True
        if option == "review_in_chat":
            with storage.database() as db:
                payload = json.loads(db.execute("SELECT payload_json FROM attention_items WHERE level='analysis'").fetchone()[0])
            assert payload["review_only"]
            prompt = payload["facts"]["excerpts"]
            assert 3800 < len(prompt) <= 4000
            assert all(word in prompt for word in (
                ref.key, "参数", "GitLab", ref.web_url, "@user20", "请求你评审", "只读评审",
                "风险", "问题", "下一步建议", "不对外发评论", "不改代码",
            ))
            assert all(f"要点{i}。" in prompt for i in range(1, 21))
            assert not any(word in prompt for word in unsafe)
        else:
            assert result["ok"] and result["feedback"]
        if option in ("review_in_chat", "dismiss"):
            assert key not in git._inbox_cards()
            assert [e["event_key"] for e in git.store.unassigned_events()] == ["new"]
            with git.store.connect() as db:
                assert db.execute("SELECT count(*) FROM forge_events WHERE status='done'").fetchone()[0] == 21
        else:
            assert len(git.store.unassigned_events()) == 22 and not git._inbox_cards()
        assert await git.resolve_attention_decision(key, **args) == {"ok": False}
        assert not git.store.find_watch(ref.key)
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("move", [False, True])
async def test_analysis_lost_receipt_keeps_snapshot(root, monkeypatch, move):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        receiver = FakeAnalyze(TimeoutError(), True)
        monkeypatch.setattr(git.ctx.attention, "analyze", receiver, raising=False)
        ref = WorkRef("gitlab", FakeSource.host, "org/app", "mr", 1)
        git.store.enqueue_events([notice(ref, k) for k in "AB"])
        await git.sensor._dispatch_pending()
        if move:
            git.store.reassign_events(["A"], "project:p")
        else:
            git.store.dismiss_unassigned(["A"])
        await git.on_load()
        git.store.enqueue_events([notice(ref, "C")])
        await git.sensor._dispatch_pending()
        first, retry, new = receiver.calls
        assert first == retry and new[-1]["count"] == 1
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("count", [13, 25])
async def test_project_match_all_groups(root, monkeypatch, count):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        receiver = FakeAnalyze()
        monkeypatch.setattr(git.ctx.attention, "analyze", receiver, raising=False)
        refs = [WorkRef("gitlab", FakeSource.host, "org/app", "mr", i+1) for i in range(count)]
        source = FakeSource()
        git.sensor.source = source
        for ref in refs:
            source.items[ref.key] = ItemSnapshot(ref, "更新", "opened", "1")
        pid = "proj-" + "a"*32
        calls = []

        async def match(topic, **data):
            group = [r["key"] for r in data["refs"]]
            calls.append(group)
            return {"matches": {refs[-1].key: {"goal_project": pid}} if refs[-1].key in group else {}}

        monkeypatch.setattr(git, "_request", match)
        git.store.enqueue_events([notice(ref, str(i)) for i, ref in enumerate(refs)])
        for _ in range(3):
            await git.sensor._dispatch_pending()
        assert [k for group in calls for k in group] == [ref.key for ref in refs]
        assert max(map(len, calls)) <= 12
        assert sum(call[-1]["count"] for call in receiver.calls) == count - 1
        assert all(e["current"]["state"] == "opened" for call in receiver.calls for e in call[-1]["events"])
        assert len(git.store.unassigned_events()) == count - 1
        assigned, = git.store.pending_events(target_id="project:" + pid, redeliver_after_sec=0)
        assert assigned["ref_key"] == refs[-1].key
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["thread:t", "project:p"])
async def test_delivery_wire_budget(root, monkeypatch, target):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        git.sensor.min_wakeup_interval_sec = 0
        monkeypatch.setattr(git.ctx, "config", dict(git.ctx.config, action_comment_mention="ignore"))
        ref = WorkRef("gitlab", FakeSource.host, "org/app", "mr", 1)
        git.store.upsert_watch(ref, target, intent="delegate")
        events = [notice(ref, str(i)) for i in range(25)]
        for i, event in enumerate(events):
            event.payload.update(excerpt='中"\n\\🚀'*240, url=ref.web_url+"x"*(70000 if i == 0 else 2500))
        git.store.enqueue_events(events)
        sent, rejected = [], []

        def emit(ctx, topic, data):
            if topic == "forge_collab.batch_ready":
                assert len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()) <= 65536
                assert data["count"] == len(data["event_keys"])
                if not rejected and data["count"] > 1:
                    rejected.append(data)
                    raise ValueError("事件数据超过体积上限")
                if target.startswith("project:"):
                    assert len(data["changes"]) == data["count"]
                sent.append(data)
            return True

        monkeypatch.setattr(type(git.ctx), "emit_domain_event", emit)
        for _ in events:
            if not git.store.counts()["pending"]:
                break
            await git.sensor._dispatch_pending()
            await git.on_delivery_settled("", dict(sent[-1], status="accepted"))
        assert rejected and all(data["attempt"] == 1 for data in sent)
        assert [k for data in sent for k in data["event_keys"]] == [e.event_key for e in events]
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("forge", ["github", "gitlab"])
async def test_pr_snapshot_metadata_reuses_poll_response(forge):
    from forge.inbox import analysis, snapshot_facts

    if forge == "github":
        source_type, endpoint, path = GitHubSource, "https://api.github.com", "/repos/org/app/pulls/7"
        body = {"user": {"login": "opener"}, "head": {"ref": "topic"}, "base": {"ref": "base"},
                "additions": 19, "deletions": 2, "changed_files": 3, "body": "Summary"}
        expected = {"additions": 19, "deletions": 2, "changed_files": 3}
    else:
        source_type, endpoint, path = GitLabSource, "https://gitlab.example.com", "/api/v4/projects/org%2Fapp/merge_requests/7"
        body = {"author": {"username": "opener"}, "source_branch": "topic", "target_branch": "base",
                "changes_count": "3", "description": "Summary"}
        expected = {"changed_files": 3}

    def handler(url, _):
        assert url == endpoint + path
        return FakeResponse(200, {"title": "Title", "state": "closed", **body})

    http = FakeHttpPort(handler)
    source = source_type(endpoint, "fake-token", http=http)
    ref = WorkRef(forge, source.host, "org/app", "mr", 7)
    snap = await source.fetch_item(ref)
    facts = analysis([{"ref_key": ref.key, "payload": {"action": "review_requested", "author": "notifier",
                      "title": "Title", "source_branch": "old"}, "created_at": "", "summary": "",
                      "current": snapshot_facts(snap)}])["facts"]
    assert len(http.calls) == 1
    assert facts["context_refs"] == [ref.key]
    (fact,) = facts["events"]
    assert fact["author"] == "@notifier" and fact["branch"] == "old"
    assert fact["current"] == {"author": "opener", "branch": {"head": "topic", "base": "base"},
                              "diff_stat": expected, "body": "Summary", "state": "closed",
                              "updated_at": "", "checks": "", "draft": False, "head": ""}


@pytest.mark.anyio
@pytest.mark.parametrize("forge", ["github", "gitlab"])
async def test_review_context_only_configured_gets_and_bounded_data(root, forge):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        token = "opaque-configured-access-token"
        if forge == "github":
            source_type, endpoint, path = GitHubSource, "https://api.github.com", "/repos/org/app/pulls/7"
            files_path, file_name, patch_field, expected_calls = path + "/files", "filename", "patch", 5
            head = {"head": {"sha": "abc"}, "state": "open"}  # must not request checks
        else:
            source_type, endpoint, path = GitLabSource, "https://gitlab.example.com", "/api/v4/projects/org%2Fapp/merge_requests/7"
            files_path, file_name, patch_field, expected_calls = path + "/diffs", "new_path", "diff", 4
            head = {"sha": "abc"}

        def handler(url, kwargs):
            assert url.startswith(endpoint + "/") and kwargs["follow_redirects"] is False
            if url == endpoint + path:
                return FakeResponse(200, {"title": "PR", **head})
            if forge == "gitlab" and url == endpoint + "/api/v4/projects/org%2Fapp":
                return FakeResponse(403)
            assert kwargs["params"] == {"page": 1, "per_page": 20}
            if url == endpoint + files_path:
                return FakeResponse(200, [{file_name: f"file-{i}", patch_field: token + "\n" + "<文>" * 6000}
                                          for i in range(25)], {"x-next-page": "2"})
            if url.endswith("/reviews"):
                return FakeResponse(403)
            return FakeResponse(200, [{"body": token + " note"}])

        http = FakeHttpPort(handler)
        source = source_type(endpoint, token, http=http)
        git.sensor.source = source
        ref = WorkRef(forge, source.host, "org/app", "mr", 7)
        result = await git.fetch_event_context(ref.key)
        assert result["metadata"]["ref"] == ref.key and result["metadata"]["head_sha"] == "abc"
        assert result["metadata"]["private"] is None and result["metadata"]["base_sha"] == ""
        assert result["files"][0]["path"] == "file-0" and len(result["files"]) == 20
        assert len(result["diff"]) < len(result["files"])
        assert len(result["diff"][0]["patch"].encode()) <= 4200
        assert any("note" in rows[0]["body"] for rows in result["comments"].values() if rows)
        if forge == "github":
            assert result["comments"]["reviews"] is None
            assert not result["coverage"]["comments"]["reviews"]["complete"]
        serialized = json.dumps(result, ensure_ascii=False)
        assert len(serialized.replace("<", "\\u003c").replace(">", "\\u003e").encode()) < 32000
        assert token not in serialized
        with pytest.raises(ValueError):
            await git.fetch_event_context(f"{forge}:other.example.com:org/app:mr:7")
        assert await git.fetch_event_context(replace(ref, kind="issue").key) is None
        assert len(http.calls) == expected_calls
        assert all("fetch_event_context" not in tool["name"] for tool in host.get(FORGE).manifest["tools"])
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("forge", ["github", "gitlab"])
@pytest.mark.parametrize("visibility,expected", [("public", False), ("private", True), ("internal", True),
                                                 ("missing", None), ("malformed", None)])
async def test_review_baseline_uses_target_forge_metadata(forge, visibility, expected):
    base, merge_base, head = "a" * 40, "b" * 40, "c" * 40
    github = forge == "github"
    endpoint = "https://api.github.com" if github else "https://gitlab.example.com"
    item = "/repos/org/app/pulls/7" if github else "/api/v4/projects/org%2Fapp/merge_requests/7"
    project = "/api/v4/projects/org%2Fapp"
    token = "opaque-configured-access-token"
    target_repo = {"default_branch": "main"}
    if visibility != "missing":
        target_repo.update(private="false" if visibility == "malformed" else visibility != "public",
                           visibility=True if visibility == "malformed" else visibility)
    payload = {
        "base": {"sha": base, "ref": "release", "repo": target_repo},
        "head": {"sha": head, "repo": {"private": not expected, "default_branch": "fork-branch"}},
    } if github else {
        "sha": head, "target_branch": "release", "source_project_id": 123,
        "diff_refs": {"base_sha": merge_base, "start_sha": base, "head_sha": head},
    }

    def handler(url, kwargs):
        assert url.startswith(endpoint + "/") and not kwargs["follow_redirects"]
        if url == endpoint + item:
            return FakeResponse(200, payload)
        if not github and url == endpoint + project:
            return FakeResponse(200, target_repo)
        assert url in {endpoint + item + suffix for suffix in ("/files", "/diffs", "/reviews", "/notes", "/comments")} | {
            f"{endpoint}/repos/org/app/issues/7/comments",
            f"{endpoint}/repos/org/app/commits/{head}/status",
            f"{endpoint}/repos/org/app/commits/{head}/check-runs",
        }  # No content/branch APIs, fork project, or requests for governance docs.
        return FakeResponse(200, [])

    http = FakeHttpPort(handler)
    source = (GitHubSource if github else GitLabSource)(endpoint, token, http=http)
    ref = WorkRef(forge, source.host, "org/app", "mr", 7)
    metadata = (await source.fetch_review_context(ref, {"base_sha": head, "base_ref": "fork-branch"}))["metadata"]
    assert (metadata["base_sha"], metadata["head_sha"], metadata["base"], metadata["default_branch"]) == (
        base, head, "release", "main")
    assert metadata["private"] is expected
    assert token not in json.dumps(metadata)
    if not github:
        assert sum(url == endpoint + project for url, _ in http.calls) == 1
        await source.fetch_item(ref)  # Routine polling does not need project metadata.
        assert http.calls[-1][0] == endpoint + item


@pytest.mark.anyio
@pytest.mark.parametrize("forge", ["github", "gitlab"])
@pytest.mark.parametrize("bad_base", [None, {}, "main", "../head", "a" * 39, "d" * 40])
async def test_review_baseline_never_falls_back_to_head_or_redacted_sha(forge, bad_base):
    token = "d" * 40
    head = "a" * 40
    if forge == "github":
        payload = {"head": {"sha": head}, "base": {"ref": "main", "sha": bad_base, "repo": None}}
        source = GitHubSource(token=token, http=FakeHttpPort(lambda url, _: FakeResponse(200, payload if url.endswith("/7") else [])))
    else:
        payload = {"sha": head, "target_branch": "main", "diff_refs": {"start_sha": bad_base, "base_sha": "b" * 40}}
        source = GitLabSource("https://gitlab.example.com", token, http=FakeHttpPort(
            lambda url, _: FakeResponse(200, payload if url.endswith("/7") else [])))
    ref = WorkRef(forge, source.host, "org/app", "mr", 7)
    result = await source.fetch_review_context(ref, {"base_sha": head})
    assert result["metadata"]["base_sha"] == ""
    assert result["metadata"]["base"] == "main" and result["metadata"]["default_branch"] == ""
    assert result["metadata"]["private"] is None
    assert token not in json.dumps(result)


@pytest.mark.parametrize("path,tier", [
    ("src/safety/guard.py", 0), ("lib/AuthorizationGate.ts", 0), ("approval_rules.py", 0),
    ("APIKey.ts", 0), ("SDKClient.ts", 0), ("ACLGuard.go", 0), ("IAMPolicy.ts", 0),
    ("db/migrations/001.sql", 0), ("storage/db.py", 0), ("sdk/client.go", 0), ("protocol.ts", 0),
    ("nested/plugin.json", 0), ("pyproject.toml", 0), ("version.py", 0), ("Cargo.toml", 0),
    ("lib/author.ts", 1), ("src/main.rs", 1), ("tests/test_storage.py", 2), ("file.test.ts", 2),
    ("file_test.go", 2), ("test_app.py", 2), ("README.md", 3), ("docs/guide.rst", 3),
    ("pnpm-lock.yaml", 3), ("dist/out.js", 3),
])
def test_diff_priority_tiers(path, tier):
    assert _diff_tier(path) == tier


@pytest.mark.anyio
async def test_gitlab_inbox_snapshot_does_not_expose_a_token_as_head_sha():
    from forge.inbox import snapshot_facts

    token = "a" * 40
    http = FakeHttpPort(lambda *_: FakeResponse(200, {"sha": token}))
    source = GitLabSource("https://gitlab.example.com", token, http=http)
    ref = WorkRef("gitlab", source.host, "org/app", "mr", 7)
    current = snapshot_facts(await source.fetch_item(ref))
    assert "head_sha" not in current
    assert token[:12] not in json.dumps(current)


@pytest.mark.anyio
@pytest.mark.parametrize("forge,forge_host", [("github", "github.com"), ("gitlab", "gitlab.example.com")])
async def test_watch_analysis_pins_base_from_delivered_snapshot(root, monkeypatch, forge, forge_host):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        receiver = FakeAnalyze()
        monkeypatch.setattr(git.ctx.attention, "analyze", receiver, raising=False)
        source = FakeSource()
        source.forge, source.host = forge, forge_host
        git.sensor.source = source
        ref = WorkRef(forge, forge_host, "org/app", "mr", 7)
        prev, head, old_base, base = ("1" * 40, "2" * 40, "3" * 40, "4" * 40)
        source.items[ref.key] = ItemSnapshot(ref, "PR", "opened", "1", head_sha=prev, base_sha=old_base, author="bob")
        assert (await git._follow("add", [ref.web_url], mode="analyze"))["ok"]

        source.items[ref.key] = replace(source.items[ref.key], head_sha=head, base_sha=base, updated_at="2")
        assert (await git.sensor.poll_once())["ok"]
        (_, _, _, _, facts), = receiver.calls
        assert facts["review_context"] == dict(reference=ref.key, head_sha=head, base_sha=base,
                                               prev_sha=prev, head_repo="", author="bob")
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("forge", ["github", "gitlab"])
@pytest.mark.parametrize("expanded", [False, True])
async def test_review_diff_prioritizes_before_truncating(forge, expanded):
    github = forge == "github"
    key, old, patch = ("filename", "previous_filename", "patch") if github else ("new_path", "old_path", "diff")
    dirs = ["docs/usage.md", "tests/app_test.go", "src/core.go", "safety/guard.py"]
    generated = ["yarn.lock", "dist/output.js"]
    rows = [{key: path, patch: "+" * (50000 if expanded else 5000)} for path in dirs[:3]]
    if expanded:
        rows.extend({key: f"docs/file-{i}.md", patch: "+unchanged priority"} for i in range(97))
    rename = "src/moved.py"
    rows += [{key: dirs[3], patch: "+guard"}, {key: rename, old: "auth/check.py", patch: "+moved"}]
    rows.extend({key: path, patch: "not attached"} for path in generated)

    def handler(url, kwargs):
        if url.endswith("/7"):
            return FakeResponse(200, {"changed_files": len(rows), "changes_count": str(len(rows))})
        if url.endswith(("/files", "/diffs")):
            page, size = kwargs["params"]["page"], kwargs["params"]["per_page"]
            return FakeResponse(200, rows[(page - 1) * size:page * size])
        return FakeResponse(200, [])

    http = FakeHttpPort(handler)
    source = GitHubSource(http=http) if github else GitLabSource("https://gitlab.example.com", "", http=http)
    ref = WorkRef(forge, source.host, "org/app", "mr", 7)
    result = await source.fetch_review_context(ref, {} if expanded else None)
    paths = [item["path"] for item in result["diff"]]
    assert paths[:4] == [dirs[3], rename, dirs[2], dirs[1]]
    assert paths[4] == dirs[0]
    assert {item["path"] for item in result["files"]}.issuperset(generated)
    assert not (set(paths) & set(generated))
    tiers = result["coverage"]["diff_tiers"]
    assert tiers["0"] == {"eligible": 2, "included": 2, "partial": 0, "omitted": 0}
    assert tiers["1"] == tiers["2"] == {"eligible": 1, "included": 1, "partial": 1, "omitted": 0}
    assert tiers["3"]["partial"] == 1
    assert result["coverage"]["generated_index_only"] == 2
    # Tier 3 is entirely left out if the higher priority patches consume the budget.
    rows[2:2] = [{key: f"src/source-{i}.go", patch: rows[2][patch]} for i in range(8)]
    result = await source.fetch_review_context(ref, {} if expanded else None)
    assert [item["path"] for item in result["diff"]][:2] == [dirs[3], rename]
    assert result["coverage"]["diff_tiers"]["3"] == {
        "eligible": 98 if expanded else 1, "included": 0, "partial": 0, "omitted": 98 if expanded else 1,
    }


@pytest.mark.anyio
@pytest.mark.parametrize('comparison,scope', [('ahead', 'compare'), ('diverged', 'head commit only'), ('large', 'head commit only')])
@pytest.mark.parametrize("full_tail", [False, True])
async def test_incremental_prefetch_index_latest_comments_and_checks(comparison, scope, full_tail):
    prev, head = '1' * 40, '2' * 40
    ref = WorkRef('github', 'github.com', 'org/app', 'mr', 7)
    changed = [{'filename': name, 'patch': 'changed', 'additions': 3, 'deletions': 1, 'status': 'modified'}
               for name in ('src/core.py', 'package-lock.json', 'dir/pnpm-lock.yaml', 'dist/out.js', 'x.min.js', 'x.tar.gz')]
    files = [{'filename': f'old/{i}.py', 'patch': 'old'} for i in range(100)] + changed

    def handler(url, kwargs):
        assert url.startswith('https://api.github.com/repos/org/app/') and not kwargs['follow_redirects']
        page = (kwargs['params'] or {}).get('page', 1)
        if url.endswith('/pulls/7'):
            return FakeResponse(200, {'head': {'sha': head, 'repo': {'full_name': 'org/app'}}, 'changed_files': len(files)})
        if url.endswith('/files'):
            return FakeResponse(200, files[(page-1)*100:page*100])
        if url.endswith(f'/compare/{prev}...{head}'):
            return FakeResponse(200, {'status': 'ahead' if comparison == 'large' else comparison,
                                      'files': changed * 50 if comparison == 'large' else changed})
        if url.endswith('/commits/' + head):
            assert comparison != 'ahead'
            return FakeResponse(200, {'sha': head, 'files': changed})
        if url.endswith(f'/commits/{head}/status'):
            return FakeResponse(200, {'sha': head, 'state': 'success', 'total_count': 1})
        if url.endswith(f'/commits/{head}/check-runs'):
            return FakeResponse(200, {'total_count': 2, 'check_runs': [
                {'name': 'lint', 'status': 'completed', 'conclusion': 'success', 'head_sha': head},
                {'name': 'stale', 'head_sha': prev}]})
        if page == 1:
            return FakeResponse(200, [{'body': 'old'}] * 20, {'Link': '<https://other.example/?page=9>; rel="last"'})
        return FakeResponse(200, [{'body': f'@mention page {page}'}] * (20 if page == 8 or full_tail else 1))

    source = GitHubSource(http=FakeHttpPort(handler))
    result = await source.fetch_review_context(ref, {'head_sha': head, 'prev_sha': prev})
    assert result['coverage']['diff_scope'] == scope
    assert len(result['files']) == 106 and result['files'][-1] == {
        'path': 'x.tar.gz', 'status': 'modified', 'additions': 3, 'deletions': 1}
    assert result['diff'] == [{'path': 'src/core.py', 'patch': 'changed'}]
    assert result['ci']['commit_status'] == 'success'
    assert result['ci']['head_sha'] == head and [r['name'] for r in result['ci']['runs']] == ['lint']
    assert all(notes[0]['body'] == '@mention page 9' for notes in result['comments'].values())
    assert all(not coverage["complete"] and coverage["fetched"] == (20 if full_tail else 21)
               for coverage in result["coverage"]["comments"].values())


@pytest.mark.anyio
@pytest.mark.parametrize('patterns,rename,notify', [('', False, False), ('docs/**', False, True), ('docs/**', True, False)])
async def test_preflight_downgrades_only_complete_ignored_updates(root, monkeypatch, patterns, rename, notify):
    from backend.core import storage

    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        receiver = FakeAnalyze()
        monkeypatch.setattr(git.ctx.attention, 'analyze', receiver, raising=False)
        src = FakeSource()
        src.forge, src.host = 'github', 'github.com'
        git.sensor.source = src
        git.sensor.ignore_paths = [patterns] if patterns else []
        ref = WorkRef('github', 'github.com', 'org/app', 'mr', 7)
        prev, head = '3' * 40, '4' * 40
        src.items[ref.key] = ItemSnapshot(ref, 'PR', 'opened', '1', head_sha=prev, author='bob', head_repo='org/app')
        assert (await git._follow('add', [ref.web_url], mode='analyze'))['ok']
        src.items[ref.key] = replace(src.items[ref.key], head_sha=head, updated_at='2')
        calls = []

        async def compare(r, before, after):
            calls.append((r.key, before, after))
            return [{'filename': 'docs/index.md', **({'previous_filename': 'src/main.py'} if rename else {})}]

        src.compare_files = compare
        assert (await git.sensor.poll_once())['ok']
        assert (await git.sensor.poll_once())['new_events'] == 0
        assert calls == ([(ref.key, prev, head)] if patterns else [])
        with storage.database() as db:
            assert db.execute("SELECT count(*) FROM attention_items WHERE level='followup'").fetchone()[0] == int(notify)
        if notify:
            assert not receiver.calls
        else:
            facts = receiver.calls[0][-1]
            assert facts['review_context'] == dict(reference=ref.key, prev_sha=prev, head_sha=head, head_repo='org/app', author='bob')
    finally:
        await host.close()


@pytest.mark.anyio
async def test_github_notification_for_object_keeps_mention_with_marker(tmp_path):
    ref = WorkRef("github", "github.com", "org/app", "mr", 7)
    api_url = "https://api.github.com/repos/org/app/pulls/7"
    notifications = []
    for i, url in enumerate((api_url, api_url + "/reviews/10", None)):
        notifications.append({"id": i, "reason": "mention", "repository": {"full_name": ref.repo},
                              "subject": {"type": "PullRequest", "url": api_url, "latest_comment_url": url}})
    source = GitHubSource(http=FakeHttpPort(
        lambda url, _: FakeResponse(200, notifications if url.endswith("/notifications") else {"login": "alice"})
    ))
    store = ForgeStore(tmp_path / "db")
    store.set_meta("inbox_baseline:github:github.com", "")
    await ForgeSensor(store, source).poll_once()
    assert [(e["payload"]["action"], e["payload"].get("object_only", False)) for e in store.unassigned_events()] == [
        ("mention", True), ("mention", False), ("mention", False)]


@pytest.mark.anyio
@pytest.mark.parametrize("analysis", [False, True])
async def test_unassigned_object_mentions_only_suppress_terminal_items(root, monkeypatch, analysis):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        analyze, notify = FakeAnalyze(), Mock(return_value=True)
        monkeypatch.setattr(git.ctx.attention, "analyze", analyze if analysis else None, raising=False)
        monkeypatch.setattr(git.ctx.attention, "upsert", notify)
        matched = []

        async def match(topic, *, refs, projects_only):
            matched.extend(ref["iid"] for ref in refs)
            return {}

        monkeypatch.setattr(git, "_request", match)
        notifications, objects = [], {}
        for i, (segment, state, object_only, title) in enumerate([
            ("issues", "open", True, "New issue"), ("pulls", "open", True, "New pull request"),
            ("pulls", "merged", True, "Merged pull request"), ("issues", "closed", True, "Closed issue"),
            ("issues", "closed", False, "New comment on closed issue"),
            ("pulls", "merged", False, "Stale review on merged PR"),
            ("pulls", "closed", False, "Stale review on closed PR"),
        ], 1):
            url = f"https://api.github.com/repos/org/app/{segment}/{i}"
            objects[url] = {"title": title, "state": "closed" if state == "merged" else state,
                            "merged_at": "2026-01-01T00:00:00Z" if state == "merged" else None,
                            "body": "Please take a look, @alice."}
            notifications.append({"id": i, "reason": "review_requested" if i >= 6 else "mention",
                                  "repository": {"full_name": "org/app"},
                                  "subject": {"type": "Issue" if segment == "issues" else "PullRequest",
                                              "title": title, "url": url,
                                              "latest_comment_url": url if object_only else url + "/comments/1"}})

        def handler(url, _):
            if url.endswith("/user"):
                return FakeResponse(200, {"login": "alice"})
            if url.endswith("/notifications"):
                return FakeResponse(200, notifications)
            return FakeResponse(200, objects[url])

        http = FakeHttpPort(handler)
        git.sensor.source = GitHubSource(http=http)
        git.store.set_meta("inbox_baseline:github:github.com", "")
        await git.sensor.poll_once()
        await git.sensor.poll_once()
        assert [WorkRef.parse(e["ref_key"]).iid for e in git.store.unassigned_events()] == [1, 2, 5]
        if analysis:
            assert matched == [1, 2, 5] and not notify.called
            assert all(call[-1]["count"] == 1 for call in analyze.calls)
            events = [call[-1]["events"][0] for call in analyze.calls]
            assert [e["iid"] for e in events] == matched
            assert all(e["action"] == "mention" and "@alice" in e["current"]["body"] for e in events)
        else:
            notify.assert_called_once()
            assert not analyze.calls and not matched
            summary = notify.call_args.kwargs["summary"]
            assert all(title in summary for title in ("New issue", "New pull request", "New comment on closed issue"))
            assert "Merged pull request" not in summary and "Closed issue" not in summary
            assert "Stale review" not in summary
        assert sum(url in objects for url, _ in http.calls) == (7 if analysis else 6)
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("forge", ["github", "gitlab"])
@pytest.mark.parametrize("case, expected", [
    ("self", ["mr_merged"]), ("external", ["comment_added"]),
    ("item_failed", ["inbox_item"]), ("notes_failed", ["inbox_item"]), ("reviews_failed", ["inbox_item"]),
    ("terminal_object", ["mr_merged"]), ("identity_failed", ["inbox_item"]),
])
async def test_opaque_inbox_mention_depends_on_poll_completeness(tmp_path, forge, case, expected):
    src = FakeSource()
    src.forge = forge
    ref = WorkRef(forge, src.host, "org/app", "mr", 7)
    store = ForgeStore(tmp_path / "db")
    sensor = ForgeSensor(store, src)
    src.items[ref.key] = ItemSnapshot(ref, "PR", "opened", "1", author="alice")
    if case == "identity_failed":
        src.identity = ""
    await sensor.bind("notify:7", ref, follow_mode="analyze", intent="delegate" if case == "identity_failed" else None)
    await sensor.poll_once()
    src.inbox = [InboxEntry("1", "mention", ref, "", "PR", "", "", object_only=case == "terminal_object")]

    async def fail(*args, **kwargs):
        raise PluginHttpError("Missing read permission")

    async def approve(*args):
        return [NoteItem(200, "alice", "Looks good", "", review_state="APPROVED")]

    if case == "self":
        src.items[ref.key] = replace(src.items[ref.key], state="merged")
        src.fetch_reviews_since = approve
        src.notes[ref.key] = [NoteItem(100, "alice", "Merging now", "")]
    elif case in ("external", "identity_failed"):
        src.notes[ref.key] = [NoteItem(100, "bob", "@alice please take a look", "")]
    elif case == "item_failed":
        src.fail_items.add(ref.key)
    elif case == "notes_failed":
        src.fetch_notes_since = fail
    elif case == "terminal_object":
        src.items[ref.key] = replace(src.items[ref.key], state="merged")
        src.fetch_notes_since = fail
    else:
        src.fetch_reviews_since = fail
    assert (await sensor.poll_once())["new_events"] == len(expected)
    assert [e["kind"] for e in store.pending_events()] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("state, kind, title", [
    ("merged", "mr_merged", "合并请求已合入"),
    ("closed", "item_closed", "已关闭"),
    ("opened", "inbox_item", None),
])
async def test_follow_review_request_uses_current_pr_state(root, monkeypatch, state, kind, title):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        src = FakeSource()
        git.sensor.source = src
        analyze, notify = FakeAnalyze(), Mock(side_effect=[False, True])
        monkeypatch.setattr(git.ctx.attention, "analyze", analyze, raising=False)
        monkeypatch.setattr(git.ctx.attention, "upsert", notify)
        ref = WorkRef("gitlab", src.host, "org/app", "mr", 7)
        target = "notify:7"
        src.items[ref.key] = ItemSnapshot(ref, "PR", "opened", "1", author="bob")
        await git.sensor.bind(target, ref, follow_mode="analyze")
        await git.sensor.poll_once()
        # A genuine open request can still lack author/body (e.g. GitHub notifications).
        src.inbox = [InboxEntry("1", "review_requested", ref, "", "PR", "", "2")]
        src.items[ref.key] = replace(src.items[ref.key], state=state, updated_at="2")
        if state != "opened":
            # Simulate a stale request already queued by an older poll/version.
            git.store.enqueue_events([replace(notice(ref, "queued"), target_id=target)])
            async def unreadable_notes(*args, **kwargs):
                raise PluginHttpError("No notes access")
            src.fetch_notes_since = unreadable_notes

        assert (await git.sensor.poll_once())["new_events"] == 1
        if state == "opened":
            assert not notify.called
            (call,) = analyze.calls
            assert call[-1]["context_refs"] == [ref.key]
        else:
            assert not analyze.calls
            assert [event["kind"] for event in git.store.pending_events()] == [kind]
            await git.sensor._dispatch_pending(immediate=target)
            first, retry = notify.call_args_list
            assert first == retry
            assert retry.kwargs["title"] == title and "请求" not in retry.kwargs["summary"]
        assert not git.store.pending_events()
    finally:
        await host.close()


@pytest.mark.anyio
async def test_gitlab_todos_preserve_author_and_note_matching(tmp_path):
    ref = WorkRef("gitlab", "gitlab.example.com", "org/app", "mr", 7)
    todos, notes = [], []

    def handler(url, _):
        path = url.rsplit("/", 1)[-1]
        return FakeResponse(200, {"user": {"username": "alice"}, "todos": todos,
                                  "7": {"author": {"username": "alice"}, "updated_at": "1"},
                                  "discussions": [{"notes": notes}]}[path])

    src = GitLabSource("https://gitlab.example.com", "", http=FakeHttpPort(handler))
    store = ForgeStore(tmp_path / "db")
    sensor = ForgeSensor(store, src)
    await sensor.bind("notify:7", ref, follow_mode="analyze")
    await sensor.poll_once()
    for i, user in enumerate(("bob", "bob", "alice"), 1):
        author = {"username": user}
        todos.append({"id": i, "action_name": "mentioned", "target_type": "MergeRequest", "target": {"iid": 7},
                      "project": {"path_with_namespace": ref.repo}, "author": author,
                      "body": "@alice question", "target_url": f"{ref.web_url}#note_{i}"})
        notes.append({"id": i, "author": author, "body": "@alice different text", "system": i == 2})
    assert (await sensor.poll_once())["new_events"] == 2
    events = {e["kind"]: e["payload"] for e in store.pending_events()}
    assert events["comment_added"]["note_id"] == 1  # Matched by note URL, not the body.
    assert events["inbox_item"]["inbox_id"] == "2"  # Rich todo survives if no note was found.


@pytest.mark.anyio
@pytest.mark.parametrize("forge, configured, identity_status", [
    ("github", False, 200), ("gitlab", False, 200), ("gitlab", True, 200), ("gitlab", True, 403),
])
async def test_commit_author_is_read_once_per_changed_head(tmp_path, forge, configured, identity_status):
    sha, head = "1" * 40, "2" * 40
    state = {"sha": sha, "owner": "bob", "author": "alice"}
    ref = WorkRef(forge, "github.com" if forge == "github" else "gitlab.example.com", "org/app", "mr", 7)
    commit_calls, identity_calls = [], []

    def handler(url, _):
        user = {"login": state["owner"], "username": state["owner"]}
        if url.endswith("/user"):
            identity_calls.append(url)
            return FakeResponse(identity_status, {"login": "alice", "username": "alice", "commit_email": "a@example.com"})
        if url.endswith("/7"):
            return FakeResponse(200, {"head": {"sha": state["sha"]}, "sha": state["sha"], "user": user, "author": user})
        if url.endswith("/commits/" + state["sha"]):
            commit_calls.append(url)
            if not state["author"]:
                return FakeResponse(403)
            return FakeResponse(200, {"author": {"login": state["author"]},
                                      "author_name": "Developer", "author_email": state["author"][0] + "@example.com"})
        if url.endswith(("/check-runs", "/status")):
            return FakeResponse(200, {})
        return FakeResponse(200, [])

    http = FakeHttpPort(handler)
    src = GitHubSource(http=http) if forge == "github" else GitLabSource("https://gitlab.example.com", "", http=http)
    store = ForgeStore(tmp_path / "db")
    sensor = ForgeSensor(store, src, usernames={(ref.forge, ref.host): "alice"} if configured else None)
    await sensor.bind("notify:7", ref, follow_mode="analyze")
    await sensor.poll_once()
    assert not commit_calls
    assert len(identity_calls) == (0 if configured else 1)
    for sha, owner, author, is_self in [(head, "bob", "alice", True), ("3" * 40, "alice", "bob", False),
                                        ("4" * 40, "alice", "", True), ("5" * 40, "bob", "", False)]:
        state.update(sha=sha, owner=owner, author=author)
        assert (await sensor.poll_once())["new_events"] == 1
        assert (await sensor.poll_once())["new_events"] == 0
        event = next(e for e in store.pending_events() if e["payload"]["sha"] == sha)
        assert event["payload"]["self_commit"] is (is_self if identity_status == 200 else owner == "alice")
    path = "repos/org/app/commits/" if forge == "github" else "projects/org%2Fapp/repository/commits/"
    assert [url.split(path)[1] for url in commit_calls] == (
        [head, "3" * 40, "4" * 40, "5" * 40] if identity_status == 200 else [])
    assert len(identity_calls) == (1 if identity_status == 200 else 4)


@pytest.mark.anyio
@pytest.mark.parametrize("prefix,kind,payload,action,default,title", [
    ("mr_merged", "mr_merged", {}, "merged", "notify", "合并请求已合入"),
    ("item_closed", "item_closed", {}, "closed", "notify", "已关闭"),
    ("new_commit", "mr_updated", {"self_commit": True}, "self_commit", "notify", "已推送新提交"),
    ("new_commit", "mr_updated", {}, "commit_pushed", "analyze", None),
    ("mr_discovered", "mr_discovered", {}, "commit_pushed", "analyze", None),
    ("review", "comment_added", {}, "comment_mention", "analyze", None),
    ("peer_hold", "peer_hold", {}, "comment_mention", "analyze", None),
    ("inbox", "inbox_item", {"action": "assigned"}, "comment_mention", "analyze", None),
    ("inbox", "inbox_item", {"action": "review_requested"}, "comment_mention", "analyze", None),
    ("ci_fail", "mr_attention", {}, "ci_failed", "analyze", None),
    ("mr_unmergeable", "mr_attention", {}, "ci_failed", "analyze", None),
    ("inbox", "mr_attention", {"action": "build_failed"}, "ci_failed", "analyze", None),
    ("ci_success", "mr_updated", {}, "ci_passed", "notify", "自动检查已通过"),
    ("mr_manual_ci", "mr_updated", {}, "ci_passed", "notify", "Git 有新动态"),
])
async def test_follow_action_settings_and_defaults(root, monkeypatch, prefix, kind, payload, action, default, title):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        setting = "action_" + action
        schema = host.get(FORGE).manifest["config_schema"]["properties"][setting]
        assert schema["default"] == default and schema["enum"] == ["analyze", "notify", "ignore"]
        assert schema["x-tier"] == "advanced" and schema["x-group"] == "事件处理策略"
        assert schema["x-widget"] == "segmented" and set(schema["x-enum-labels"]) == set(schema["enum"])
        analyze, notify = FakeAnalyze(), Mock(return_value=True)
        monkeypatch.setattr(git.ctx.attention, "analyze", analyze, raising=False)
        monkeypatch.setattr(git.ctx.attention, "upsert", notify)
        alternate = "notify" if default == "analyze" else "analyze"
        for i, (mode, override, expected) in enumerate([
            ("analyze", None, default), ("analyze", "ignore", "ignore"),
            ("analyze", alternate, alternate),
            ("continuous", "analyze", "notify"), ("continuous", "ignore", "ignore"),
        ]):
            analyze.calls.clear()
            notify.reset_mock()
            monkeypatch.setattr(git.ctx, "config", {setting: override} if override else {})
            ref = WorkRef("gitlab", "gitlab.example.com", "org/app", "mr", i + 1)
            target = f"notify:{ref.iid}"
            git.store.upsert_watch(ref, target, intent="own_pr", follow_mode=mode)
            git.store.enqueue_events([ForgeEvent(f"{prefix}:{ref.key}:{i}", target, ref, kind, "Test update", payload)])
            await git.sensor._dispatch_pending(immediate=target)
            assert not git.store.pending_events()
            assert bool(analyze.calls) is (expected == "analyze")
            assert notify.call_count == int(expected == "notify")
            if notify.called:
                assert notify.call_args.kwargs["level"] == "followup"
                if title:
                    assert notify.call_args.kwargs["title"] == title
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("comment_policy", ["analyze", "notify"])
async def test_follow_action_batch_filters_ignored_and_keeps_notify_context(root, monkeypatch, comment_policy):
    host = await new_host(root)
    try:
        git = await enable(host, FORGE)
        analyze, notify = FakeAnalyze(False, True), Mock(return_value=True)
        monkeypatch.setattr(git.ctx.attention, "analyze", analyze, raising=False)
        monkeypatch.setattr(git.ctx.attention, "upsert", notify)
        monkeypatch.setattr(git.ctx, "config", {"action_ci_passed": "ignore", "action_comment_mention": comment_policy})
        ref = WorkRef("github", "github.com", "org/app", "mr", 7)
        target = "notify:7"
        git.store.upsert_watch(ref, target, intent="own_pr", follow_mode="analyze")
        git.store.enqueue_events([
            ForgeEvent("ci_success:7", target, ref, "mr_updated", "ignored check"),
            ForgeEvent("mr_merged:7", target, ref, "mr_merged", "merged update"),
            ForgeEvent("note:7", target, ref, "comment_added", "external question"),
        ])
        await git.sensor._dispatch_pending(immediate=target)
        if comment_policy == "analyze":
            assert {e["event_key"] for e in git.store.pending_events()} == {"mr_merged:7", "note:7"}
            await git.sensor._dispatch_pending(immediate=target)
            assert len(analyze.calls) == 2 and analyze.calls[0] == analyze.calls[1] and not notify.called
            assert set(analyze.calls[0][-1]["changes"]) == {"merged update", "external question"}
        else:
            notify.assert_called_once()
            assert not analyze.calls
            summary = notify.call_args.kwargs["summary"]
            assert "merged update" in summary and "external question" in summary and "ignored check" not in summary
        assert not git.store.pending_events()
    finally:
        await host.close()


@pytest.mark.anyio
@pytest.mark.parametrize("forge", ["github", "gitlab"])
async def test_prefetch_comment_metadata_byte_budgets_and_coverage(forge):
    stamp = "2026-01-01T01:00:00Z"
    token = "opaque-configured-access-token"
    ref = WorkRef(forge, "github.com" if forge == "github" else "gitlab.example.com", "org/app", "mr", 7)
    note = {"id": 123, "user": {"login": "reviewer"}, "author": {"username": "reviewer"},
            "html_url": ref.web_url + "#discussion_r123" if forge == "github" else None,
            "created_at": stamp, "body": "Looks good", "path": "src/app.py", "line": 9}

    def handler(url, _):
        if url.endswith("/7"):
            return FakeResponse(200, {"merged_at": stamp, "updated_at": stamp})
        if url.endswith("/reviews"):
            return FakeResponse(200, [dict(note, created_at="", submitted_at=stamp, state="APPROVED")])
        if url.endswith("/pulls/7/comments"):
            return FakeResponse(200, [note])
        if url.endswith("/issues/7/comments"):
            return FakeResponse(200, [dict(note, id=i, body=token + "评" * 1600) for i in range(5)])
        if url.endswith("/notes"):
            return FakeResponse(200, [note, dict(note, system=True, body="System update")])
        return FakeResponse(200, [])

    http = FakeHttpPort(handler)
    src = GitHubSource(token=token, http=http) if forge == "github" else GitLabSource("https://gitlab.example.com", token, http=http)
    result = await src.fetch_review_context(ref, {})
    assert result["metadata"]["merged_at"] == result["metadata"]["updated_at"] == stamp
    kind = "inline" if forge == "github" else "notes"
    assert result["comments"][kind] == [{"id": 123, "author": "reviewer", "created_at": stamp,
                                        "url": note["html_url"] or ref.web_url + "#note_123", "path": "src/app.py",
                                        "line": 9, "body": "Looks good"}]
    assert result["coverage"]["comments"][kind] == {"complete": True, "fetched": 1, "included": 1, "truncated_bodies": 0}
    if forge == "github":
        review = result["comments"]["reviews"][0]
        assert review["state"] == "APPROVED" and review["created_at"] == stamp
        rows = result["comments"]["discussion"]
        assert 1200 < _evidence_size(rows[0]["body"]) <= 3200
        assert _evidence_size(rows) <= 10000 and token not in json.dumps(rows)
        assert result["coverage"]["comments"]["discussion"] == {
            "complete": False, "fetched": 5, "included": len(rows), "truncated_bodies": len(rows),
        }
        compact = await src.fetch_review_context(ref)
        rows = compact["comments"]["discussion"]
        assert _evidence_size(rows) <= 1600 and _evidence_size(rows[0]["body"]) <= 1200
