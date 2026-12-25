"""Contract and behavior tests for neko-plugin-forge-collab (SDK 1.4 + ctx.http)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import DEV_PROJECTS, REPO, enable, new_host

FORGE = "neko-plugin-forge-collab"
PLUGIN_ROOT = REPO / "plugins" / FORGE
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from forge.sensor import ForgeSensor  # noqa: E402
from forge.sources import AiOrgPresence, GitHubSource, GitLabSource  # noqa: E402
from forge.store import ForgeStore  # noqa: E402
from forge.types import (  # noqa: E402
    InboxEntry,
    ItemSnapshot,
    NoteItem,
    PeerStatus,
    WorkRef,
)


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
async def test_cross_plugin_domain_event_roundtrip_and_auto_watch(root, tmp_path: Path):
    """End-to-end: forge-collab -> EventBus -> dev-projects anchor turn -> finalize() -> auto-ack & auto-watch."""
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
            dp_pkg.models.Create(title="Demo Project", repo_path=str(repo), default_branch="main")
        )
        pid = created["summary"]["id"]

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
        await forge_plugin.sensor.bind(pid, issue, establish_baseline=True)

        src.items[issue.key] = ItemSnapshot(
            ref=issue, title="Main Issue", state="opened", updated_at=now_iso, created_at=old_iso, author="alice"
        )
        src.notes[issue.key] = [NoteItem(201, "bob", "Please review the patch", now_iso)]
        res = await forge_plugin.sensor.poll_once()
        assert res["ok"] and res["new_events"] == 1

        for _ in range(50):
            watched = {w["ref_key"] for w in forge_plugin.store.list_watches(target_id=pid)}
            if forge_plugin.store.counts()["pending"] == 0 and fresh_issue.key in watched:
                break
            await asyncio.sleep(0.05)

        assert len(seen_prompts) == 1
        assert "Please review the patch" in seen_prompts[0]
        assert forge_plugin.store.counts()["pending"] == 0
        assert fresh_issue.key in {w["ref_key"] for w in forge_plugin.store.list_watches(target_id=pid)}
    finally:
        await host.close()
