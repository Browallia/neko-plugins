import asyncio
import importlib
import json
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from conftest import mock_outbound
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.api.plugins import router
from backend.core import config, events, storage
from backend.plugins import manager
from backend.runtime import codex_catalog, runners

SECRET = "sk-1234abcdefGH567890XYZ"
REPO = Path(__file__).resolve().parents[1]
ID = "neko-plugin-dev-projects"
PLUGIN = f"/api/plugins/{ID}"
BASE = PLUGIN + "/api/projects"


def module(name):
    package = manager.host().get(ID)
    return importlib.import_module(f"{package.modules.namespace}.projects.{name}")


def ensure_schema(db):
    module("schema").ensure_schema(db)


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def commit(path):
    git(path, "add", "-A")
    git(path, "commit", "-qm", "change")
    return git(path, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def isolated_sources(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("NEKO_CODEX_SQUADS_DIR", str(tmp_path / ".codex-squad/squads-v2"))


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    git(root, "config", "commit.gpgsign", "false")
    (root / "initial").write_text("base\n")
    commit(root)
    return root


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.MEM.mkdir()
    published, calls = [], []

    def publish(kind, subject=None, payload=None):
        if kind == "plugin_event":
            assert payload["plugin_id"] == subject == ID
            assert payload["droppable"] == (payload["event"] == "project_message_delta")
            published.append(
                dict(type=payload["event"], id=subject, **payload["payload"])
            )

    async def execute(
        task, context, progress, cancel, *, on_session, on_delta, on_step, control
    ):
        calls.append(task)
        await progress("分析 " + SECRET)
        await on_session(task["native_session_id"] or "native-" + task["title"])
        await on_delta("开始\n" + SECRET[:9])
        await on_delta(SECRET[9:])
        return runners.RunnerResult("开始\n" + SECRET)

    monkeypatch.setattr(events, "publish", publish)
    storage.init()

    @asynccontextmanager
    async def lifespan(app):
        service = manager.PluginManager(
            tmp_path, builtins=REPO / "plugins", runtime_executor=execute
        )
        await service.start()
        manager.set_host(service)
        try:
            yield
        finally:
            await service.close()
            manager.set_host(None)

    app = FastAPI(lifespan=lifespan)
    app.include_router(router)
    with TestClient(app) as api:
        assert api.patch(
            PLUGIN + "/config", json={"config": {"copilot_bridge_enabled": False}}
        ).is_success
        assert api.post(PLUGIN + "/enable").json()["status"] == "active"
        api.port = manager.host().get(ID).instance.ctx.runtime
        api.published = published
        api.calls = calls
        yield api


@pytest.fixture
def room(client, repo):
    result = client.post(
        BASE,
        json=dict(
            title="项目",
            repo_path=str(repo),
            slug="squad",
            criteria=[dict(id="c1", text="实现"), dict(id="c2", text="验证")],
        ),
    )
    assert result.status_code == 201, result.text
    return BASE + "/" + result.json()["summary"]["id"]


def wait_until(condition):
    end = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < end, "turn timed out"
        time.sleep(0.01)


def dispatch(api, room, *slots, revision=1):
    response = api.post(
        room + "/slots", json=dict(expected_revision=revision, slots=slots)
    )
    assert response.status_code == 200, response.text
    wait_until(lambda: not module("runtime")._workers)
    return api.get(room).json()["slots"]


@pytest.fixture
def domain_events(client, monkeypatch):
    ctx = manager.host().get(ID).instance.ctx
    emit = ctx.emit_domain_event
    seen = []

    def record(name, data):
        seen.append((name, data))
        return emit(name, data)

    monkeypatch.setattr(ctx, "emit_domain_event", record)
    return seen


def forge_batch(client, target, message="follow up", keys=("b", "a"), attempt=1):
    data = dict(target_id=target, message=message, event_keys=list(keys), count=len(keys), attempt=attempt)
    instance = manager.host().get(ID).instance
    client.portal.call(instance.on_forge_batch, "forge_collab.batch_ready", data)
    suffix = f":a{attempt}" if attempt > 1 else ""
    return dict(
        target_id=target,
        request_id=str(uuid5(NAMESPACE_URL, f"forge:{target}:" + ",".join(sorted(keys)) + suffix)),
        event_keys=list(keys),
    )


@pytest.mark.parametrize("prefix", ["", "project:"])
def test_forge_project_settles_original_target_and_reacks_retry(
    client, room, domain_events, prefix
):
    target = prefix + room.rsplit("/", 1)[1]
    receipt = forge_batch(client, target)
    wait_until(lambda: domain_events)
    expected = ("dev_projects.delivery_settled", dict(**receipt, status="done"))
    assert domain_events == [expected]
    messages = client.get(room + "/messages").json()["messages"]
    assert [m["status"] for m in messages] == ["done", "done"]
    assert messages[0]["text"] == "follow up"
    assert messages[0]["request_id"] == receipt["request_id"]
    forge_batch(client, target)
    assert domain_events == [expected, expected]
    # Retry with attempt=2 after a lost acknowledgement must re-ack without replaying the finished turn.
    retry_receipt = forge_batch(client, target, attempt=2)
    assert domain_events[-1] == ("dev_projects.delivery_settled", dict(**retry_receipt, status="done"))
    # Retry with attempt=3 also inspects prior attempts and does not replay.
    retry3_receipt = forge_batch(client, target, attempt=3)
    assert domain_events[-1] == ("dev_projects.delivery_settled", dict(**retry3_receipt, status="done"))
    assert len(client.calls) == 1
    assert not module("runtime")._external_batches


def test_forge_project_archived_and_deleted_settle_archived(client, room, domain_events):
    pid = room.rsplit("/", 1)[1]
    rev = client.get(room).json()["state"]["revision"]
    assert client.patch(room + "/state", json=dict(expected_revision=rev, archive=True)).status_code == 200
    receipt = forge_batch(client, "project:" + pid, keys=("arch-1",))
    assert domain_events[-1] == ("dev_projects.delivery_settled", dict(**receipt, status="archived"))
    missing = forge_batch(client, "project:nonexistent-proj", keys=("del-1",))
    assert domain_events[-1] == ("dev_projects.delivery_settled", dict(**missing, status="archived"))


def test_external_watches_synced_via_domain_event_and_served_locally(client, room):
    pid = room.rsplit("/", 1)[1]
    instance = manager.host().get(ID).instance
    sample = [{"ref_key": "github:github.com:o/r:mr:9", "forge": "github", "host": "github.com", "repo": "o/r", "kind": "mr", "iid": 9, "last_state": "opened", "last_ci_status": "success"}]
    client.portal.call(
        instance.on_forge_watches_updated,
        "forge_collab.watches_updated",
        {"project_id": pid, "watches": sample},
    )
    resp = client.get(room + "/external-watches")
    assert resp.status_code == 200
    assert resp.json()["watches"] == sample


def test_forge_thread_resumes_only_native_session_and_settles_after_turn(
    client, codex_dirs, repo, domain_events
):
    _, home = codex_dirs
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads(id TEXT, archived INTEGER, cwd TEXT)")
        db.execute("INSERT INTO threads VALUES('native',0,?)", (str(repo),))
    executor = client.port.executor
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        started.set()
        await asyncio.wait_for(release.wait(), 5)
        return await executor(*args, **kwargs)

    client.port.executor = delayed
    receipt = forge_batch(client, "thread:native", "review " + SECRET)
    wait_until(started.is_set)
    forge_batch(client, "thread:native", "review " + SECRET)
    queued = forge_batch(client, "thread:native", "second", ("next",))
    assert not domain_events
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("UPDATE threads SET archived=1 WHERE id='native'")
    client.portal.call(release.set)
    wait_until(lambda: len(domain_events) == 2)
    assert domain_events == [
        ("dev_projects.delivery_settled", dict(**receipt, status="done")),
        ("dev_projects.delivery_settled", dict(**queued, status="archived")),
    ]
    task, = client.calls
    assert task["native_session_id"] == "native" and task["require_session"]
    assert task["workdir"] == str(repo) and task["target_provider"] == "codex"
    assert task["_followup_prompt"] == "review [已脱敏]"
    assert SECRET not in str(task)
    with module("host").database() as db:
        for table in ("projects", "project_messages", "desktop_threads", "desktop_turns"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()


def test_forge_thread_archived_deleted_and_unavailable_database(
    client, codex_dirs, domain_events
):
    _, home = codex_dirs
    path = home / "state_5.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE threads(id TEXT, archived INTEGER, cwd TEXT)")
        db.execute("INSERT INTO threads VALUES('closed',1,NULL)")
    for tid in ("closed", "deleted"):
        receipt = forge_batch(client, "thread:" + tid)
        wait_until(lambda: domain_events)
        assert domain_events.pop() == (
            "dev_projects.delivery_settled", dict(**receipt, status="archived")
        )
    path.rename(home / "unavailable")
    receipt = forge_batch(client, "thread:unknown")
    wait_until(lambda: domain_events)
    assert domain_events == [
        ("dev_projects.delivery_settled", dict(**receipt, status="failed"))
    ]
    assert not path.exists() and not client.calls


def test_forge_native_error_is_terminal_without_leaking_details(
    client, codex_dirs, repo, domain_events
):
    _, home = codex_dirs
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads(id TEXT, archived INTEGER, cwd TEXT)")
        db.execute("INSERT INTO threads VALUES('native',0,?)", (str(repo),))

    async def fail(*args, **kwargs):
        raise RuntimeError(SECRET)

    client.port.executor = fail
    receipt = forge_batch(client, "thread:native")
    wait_until(lambda: domain_events)
    assert domain_events == [
        ("dev_projects.delivery_settled", dict(**receipt, status="failed"))
    ]


def test_watch_external_optional_intent_and_mcp_schema(client, room, domain_events):
    pid = room.rsplit("/", 1)[1]
    urls = ["https://github.com/org/repo/pull/17"]
    intents = ["own_pr", "delegate", "dependency", "mention_only"]
    for intent in [None, *intents]:
        body = dict(urls=urls)
        if intent:
            body["intent"] = intent
        assert client.post(room + "/watch-external", json=body).is_success
        assert domain_events.pop() == (
                "dev_projects.watch_requested", dict(target_id="project:" + pid, mode="explicit", **body)
        )
    for bad in ({"intent": "own_pr"}, {"urls": urls, "intent": "other"}):
        assert client.post(room + "/watch-external", json=bad).status_code == 422
    assert not domain_events
    listing = subprocess.check_output(
        ["node", str(REPO / "plugins" / ID / "mcp_bridge.mjs")],
        text=True, input='{"id":1,"method":"tools/list"}\n', timeout=10,
    )
    tools = {t["name"]: t["inputSchema"] for t in json.loads(listing)["result"]["tools"]}
    schema = tools["neko_projects.squad_watch_external"]
    assert schema["required"] == ["project_id", "urls"]
    assert schema["properties"]["intent"]["enum"] == intents
    assert "intent" not in tools["neko_projects.squad_unwatch_external"]["properties"]


def test_forge_dispatch_reports_only_independent_worktree(client, room, repo, domain_events):
    git(repo, "remote", "add", "origin", "git@github.com:org/repo.git")
    response = client.post(
        room + "/slots",
        json=dict(expected_revision=1, slots=[
            dict(slot_id="dev", task="work", touches=["src/**"]),
            dict(slot_id="review", task="review", workspace="shared", read_only=True),
        ]),
    )
    assert response.is_success
    slot = response.json()["slots"][0]
    wait_until(lambda: not module("runtime")._workers)
    pid = room.rsplit("/", 1)[1]
    assert domain_events == [
        ("dev_projects.branch_watch_requested", dict(
            target_id="project:" + pid, forge="github", host="github.com",
            repo="org/repo", branch=slot["branch"], intent="own_pr",
        ))
    ]
    domain_events.clear()
    key = "branch." + slot["branch"]
    git(repo, "config", key + ".remote", "origin")
    git(repo, "config", key + ".merge", "refs/heads/published/dev")
    assert client.get(room).is_success
    assert "published/dev" in [data["branch"] for _, data in domain_events]


def test_forge_sync_reports_origin_upstream_and_rejects_trunk(
    client, repo, codex_dirs, domain_events
):
    squads, home = codex_dirs
    git(repo, "remote", "add", "origin", f"https://user:{SECRET}@gitlab.test/a/b/c.git")
    path = squads / "desk/roles/dev"
    git(repo, "worktree", "add", "-qb", "local/dev", str(path), "main")
    git(path, "config", "branch.local/dev.remote", "origin")
    git(path, "config", "branch.local/dev.merge", "refs/heads/remote/dev")
    rollout(home, "anchor", native("user", "start"))
    write_squad(squads, repo, "desk", "anchor", status="active", slots=[
        dict(slotId="dev", branch="local/dev", worktreePath=str(path),
             baseSha=git(path, "rev-parse", "HEAD"), rounds=[dict(stage="running")])
    ])
    assert sync_desktop(client) == ["desk"]
    expected = dict(target_id="project:desk", forge="gitlab", host="gitlab.test",
                    repo="a/b/c", intent="own_pr")
    assert domain_events == [
        ("dev_projects.branch_watch_requested", dict(**expected, branch=branch))
        for branch in ("local/dev", "remote/dev")
    ]
    assert SECRET not in str(domain_events)
    domain_events.clear()
    git(path, "config", "branch.local/dev.merge", "refs/heads/release/1.0")
    assert not sync_desktop(client)
    assert all(data["branch"] == "local/dev" for _, data in domain_events)
    workspace = module("git_workspace")
    for branch in ("main", "master", "develop", "release/1.0", "HEAD", "Main"):
        assert not workspace.feature_branch(branch)
    assert workspace.forge_origin("ssh://git@gitlab.test:2222/a/b/c.git") == dict(
        forge="gitlab", host="gitlab.test", repo="a/b/c"
    )
    assert workspace.forge_origin("file:///some/local/repo") is None


def test_schema_and_snapshot_projections(client, room, monkeypatch):
    with module("host").database() as db:
        db.execute("BEGIN IMMEDIATE")
        ensure_schema(db)
        ensure_schema(db)
        assert db.in_transaction
    monkeypatch.setattr(
        module("git_workspace"),
        "git",
        lambda *a, **kw: pytest.fail("Git in snapshot read"),
    )
    (info,) = client.get(BASE).json()["items"]
    assert info["lifecycle"] == "idle"
    assert info["revision"] == 1
    assert info["integration_branch"] == "neko/proj/squad"
    assert info["criteria_progress"] == {"verified": 0, "total": 2}
    assert client.get(BASE + "/desktop-sidebar").json()["projects"] == [
        dict(
            id=info["id"],
            title="项目",
            lifecycle="idle",
            anchor_thread_id=None,
            has_open_gate=False,
            members=[],
        )
    ]


def test_state_gate_archive_and_redaction(client, room):
    url = room + "/state"

    def patch(rev, **kwargs):
        return client.patch(url, json=dict(expected_revision=rev, **kwargs))

    for rev in (True, 0, "1", 1.0, None):
        assert patch(rev, archive=True).status_code == 422
    gate = dict(
        id="g",
        kind="blueprint",
        title="设计",
        question=SECRET,
        options=[dict(id="a", label="确认")],
        recommended_option_id="a",
    )
    opened = patch(
        1,
        patch=dict(
            intent=SECRET,
            active_gate=gate,
            contracts=[SECRET],
            invariants=[SECRET],
            open_blockers=[dict(id="b", summary=SECRET)],
        ),
    )
    assert SECRET not in opened.text
    assert opened.json()["summary"]["attention_summary"] == "待拍板：设计"
    assert client.get(BASE + "/desktop-sidebar").json()["projects"][0]["has_open_gate"]
    stale = patch(1, archive=True)
    assert stale.status_code == 409
    assert stale.json() == {
        "detail": {"message": "版本已更新，请刷新后重试", "current": opened.json()}
    }
    assert (
        patch(
            2, resolve_gate=dict(id="g", status="approved", option_id="invalid")
        ).status_code
        == 422
    )
    resolved = patch(
        2,
        resolve_gate=dict(id="g", status="approved", option_id="a"),
        patch=dict(open_blockers=[]),
        verify_criteria=["c1"],
    ).json()
    assert resolved["state"]["active_gate"]["resolution_text"] == "确认"
    assert resolved["summary"]["criteria_progress"]["verified"] == 1
    assert resolved["summary"]["lifecycle"] == "idle"
    assert (
        patch(3, resolve_gate=dict(id="g", status="changes_requested")).status_code
        == 409
    )
    assert patch(3, archive=True).json()["summary"]["lifecycle"] == "archived"
    assert not client.get(BASE).json()["items"]
    assert client.get(BASE + "?include_archived=true").json()["items"][0]["archived_at"]
    assert client.get(room + "/messages").json()["run_state"] == "archived"
    assert patch(4, archive=False).json()["summary"]["revision"] == 5
    with module("host").database() as db:
        assert SECRET not in db.execute("SELECT document FROM projects").fetchone()[0]


def test_concurrent_writers(client, room):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda title: client.patch(
                    room + "/state",
                    json=dict(expected_revision=1, patch=dict(title=title)),
                ),
                ["one", "two"],
            )
        )
    success, stale = sorted(results, key=lambda r: r.status_code)
    assert [success.status_code, stale.status_code] == [200, 409]
    assert stale.json()["detail"]["current"] == success.json()


def test_dirty_outside_forbid_and_rename(client, room, repo):
    (slot,) = dispatch(
        client,
        room,
        dict(slot_id="dev", task="写", touches=["src/**"], forbid=["src/private/**"]),
    )
    path = Path(slot["worktree_path"])
    assert path != repo and git(path, "branch", "--show-current") == slot["branch"]
    assert slot["thread_id"] == "native-dev" and slot["receipt_status"] == "done"
    integrate = room + "/slots/dev/integrate"
    payload = dict(expected_revision=3)
    (path / "src/private").mkdir(parents=True)
    (path / "src/private/x").write_text("sensitive")
    assert client.post(integrate, json=payload).status_code == 409
    dirty = client.get(room).json()
    assert dirty["slots"][0]["dirty_count"] == 1
    assert dirty["slots"][0]["forbid_violations"] == ["src/private/x"]
    assert dirty["summary"]["lifecycle"] == "exception"
    commit(path)
    payload["expected_revision"] = client.get(room).json()["state"]["revision"]
    assert (
        client.post(integrate, json=payload).json()["detail"]
        == "槽位有未提交或越界改动"
    )
    (path / "src/private/x").unlink()
    (path / "initial").rename(path / "src/from")
    commit(path)
    refreshed = client.get(room).json()
    payload["expected_revision"] = refreshed["state"]["revision"]
    invalid = refreshed["slots"][0]
    assert invalid["dirty_count"] == 0
    assert invalid["outside_touches"] == ["initial"]
    assert client.post(integrate, json=payload).status_code == 409
    assert git(repo, "rev-parse", "neko/proj/squad") == git(repo, "rev-parse", "main")


def test_parallel_worktrees_integrate_and_diff(client, room, repo):
    base = git(repo, "rev-parse", "main")
    a, b = dispatch(
        client,
        room,
        dict(slot_id="a", task="A", criteria_ids=["c1"], touches=["a/**"]),
        dict(slot_id="b", task="B", touches=["b.txt"]),
    )
    first, second = Path(a["worktree_path"]), Path(b["worktree_path"])
    (first / "a").mkdir()
    (first / "a/file").write_text("line 1\n" + SECRET + "\n")
    (second / "b.txt").write_text("b\n")
    sha = commit(first)
    commit(second)
    assert not (first / "b.txt").exists()
    detail = client.get(room).json()
    assert detail["slots"][0]["changed_files"] == [
        dict(path="a/file", status="A", additions=2, deletions=0)
    ]
    assert SECRET not in json.dumps(detail)
    diff = client.get(room + "/slots/a/diff", params={"path": "a/file"}).json()
    assert (
        not diff["truncated"]
        and "+line 1" in diff["diff"]
        and SECRET not in diff["diff"]
    )
    url = room + "/slots/a/integrate"
    assert client.post(url, json={"expected_revision": 1}).status_code == 409
    done = client.post(
        url,
        json={
            "expected_revision": detail["state"]["revision"],
            "verify_criteria": ["c2"],
        },
    )
    assert done.status_code == 200, done.text
    assert done.json()["integrated_commit"] == sha
    assert done.json()["changed_files"] == ["a/file"]
    assert done.json()["project"]["summary"]["criteria_progress"]["verified"] == 2
    merged = client.post(
        room + "/slots/b/integrate",
        json={"expected_revision": done.json()["project"]["state"]["revision"]},
    )
    assert merged.status_code == 200, merged.text
    tip = git(repo, "rev-parse", "neko/proj/squad")
    assert merged.json()["integrated_commit"] == tip
    assert git(repo, "ls-tree", "-r", "--name-only", tip).splitlines() == [
        "a/file",
        "b.txt",
        "initial",
    ]
    assert git(repo, "rev-parse", "HEAD") == base
    assert not git(repo, "status", "--porcelain")


def test_diff_size_and_escape_rejected(client, room, tmp_path):
    for sid in ("../bad", ".git", "/tmp/a", "a/b", "a\\b", "x.."):
        assert (
            client.post(
                room + "/slots",
                json=dict(expected_revision=1, slots=[dict(slot_id=sid, task="x")]),
            ).status_code
            == 422
        )
    (slot,) = dispatch(client, room, dict(slot_id="dev", task="x"))
    path = Path(slot["worktree_path"])
    (path / "huge").write_text("文\n" * 60000)
    (path / "link").symlink_to(tmp_path)
    url = room + "/slots/dev/diff"
    for name in (
        "../secret",
        str(tmp_path),
        "link/agent.sqlite3",
        ".git",
        ".",
        "link",
        "a\\..\\file",
    ):
        assert client.get(url, params=dict(path=name)).status_code == 422
    resp = client.get(url, params=dict(path="huge"))
    assert resp.status_code == 200, resp.text
    assert (
        resp.json()["truncated"]
        and 100000 < len(resp.json()["diff"].encode()) <= 128 * 1024
    )
    path.rename(path.with_name("real"))
    path.symlink_to(tmp_path)
    assert client.get(url, params=dict(path="huge")).status_code == 422


def test_messages_idempotency_stream_and_cursor(client, room):
    url = room + "/messages"
    rid = str(uuid4()).upper()
    invalid = client.post(url, json=dict(text=SECRET, request_id=SECRET))
    assert invalid.status_code == 422 and SECRET not in invalid.text
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: client.post(
                    url, json=dict(text=SECRET, request_id=rid)
                ).json(),
                range(4),
            )
        )
    assert sum(not r["deduplicated"] for r in results) == 1
    assert len({r["message"]["id"] for r in results}) == 1
    assert all(r["message"]["request_id"] == rid for r in results)
    wait_until(lambda: not module("runtime")._workers)
    assert len(client.calls) == 1
    page = client.get(url, params=dict(limit=1)).json()
    assert page["thread_id"] == "native-项目" and page["run_state"] == "idle"
    (assistant,) = page["messages"]
    assert assistant["activities"] and assistant["status"] == "done"
    prior = client.get(url, params=dict(cursor=page["next_cursor"])).json()
    assert prior["messages"][0]["request_id"] == rid and not prior["next_cursor"]
    assert all(
        e["id"] == ID and e["project_id"] == room.split("/")[-1]
        for e in client.published
    )
    stream = [e for e in client.published if e["type"] != "project_updated"]
    assert [e["type"] for e in stream] == [
        "project_turn_started",
        "project_message_delta",  # live, redacted activity
        "project_message_delta",
        "project_message_delta",
        "project_turn_done",
    ]
    assert all(
        e["message_id"] == assistant["id"] and e["request_id"] == rid for e in stream
    )
    assert [e["seq"] for e in stream[1:-1]] == [1, 2, 3]
    assert stream[1]["activities"] == assistant["activities"]
    assert "".join(e["delta"] for e in stream[1:-1]) == assistant["text"]
    assert SECRET not in str(client.published) + str(results) + str(page)
    with module("host").database() as db:
        assert SECRET not in str(
            [tuple(row) for row in db.execute("SELECT * FROM project_messages")]
        )
    client.post(url, json=dict(text="next", request_id=str(uuid4())))
    wait_until(lambda: not module("runtime")._workers)
    assert client.calls[1]["native_session_id"] == page["thread_id"]


def test_clean_slot_steer_and_sidebar(client, room):
    (slot,) = dispatch(
        client, room, dict(slot_id="review", continuity="clean", task="看")
    )
    assert slot["read_only"] and slot["worktree_path"] == client.calls[0]["workdir"]
    assert runners.subtask_sandbox(client.calls[0]) == "read-only"
    assert (
        client.post(
            room + "/slots/review/integrate", json={"expected_revision": 3}
        ).status_code
        == 422
    )
    url = room + "/slots/review/steer"
    payload = dict(text="再看", request_id=str(uuid4()))
    assert not client.post(url, json=payload).json()["deduplicated"]
    assert client.post(url, json=payload).json()["deduplicated"]
    assert client.post(url, json={**payload, "text": "不同消息"}).status_code == 409
    wait_until(lambda: not module("runtime")._workers)
    assert (
        len(client.calls) == 2
        and client.calls[-1]["native_session_id"] == "native-review"
    )
    assert not client.get(room + "/messages").json()["messages"]
    (member,) = client.get(BASE + "/desktop-sidebar").json()["projects"][0]["members"]
    assert member["thread_id"] == slot["thread_id"] and member["sidebar_hidden"]
    assert client.get(room).json()["state"]["revision"] == 5
    for rev, action in enumerate(["accept_slots", "retire_slots"], start=5):
        assert (
            client.patch(
                room + "/state", json={"expected_revision": rev, action: ["review"]}
            ).status_code
            == 200
        )
    assert not client.get(BASE + "/desktop-sidebar").json()["projects"][0]["members"]


def test_live_steer_and_fallback_session(client, room):
    turns = []

    async def live(task, context, progress, cancel, *, control, **kwargs):
        turns.append(control.initial_message_id)
        await asyncio.wait_for(control.steer_event.wait(), timeout=5)
        await control.complete_turn(turns[0], "first", "done")
        followup = await control.pop_next()
        turns.append(followup.content)
        return runners.RunnerResult("second", meta=dict(native_session_id="native"))

    client.port.executor = live
    url = room + "/messages"
    client.post(url, json=dict(text="first", request_id=str(uuid4())))
    wait_until(lambda: turns)
    assert client.get(BASE).json()["items"][0]["lifecycle"] == "active"
    client.post(url, json=dict(text="second", request_id=str(uuid4()), mode="steer"))
    wait_until(lambda: not module("runtime")._workers)
    assert turns[1].startswith("second\n") and "[Standing Squad]" in turns[1]
    page = client.get(url).json()
    assert page["thread_id"] == "native"
    assert [m["text"] for m in page["messages"]] == [
        "first",
        "first",
        "second",
        "second",
    ]


def test_explicit_base_and_deleted_subtree(client, repo):
    folder = repo / "gone"
    folder.mkdir()
    (folder / "a").write_text("one")
    (folder / "b").write_text("two")
    base = commit(repo)
    git(repo, "branch", "other")
    request = dict(title="multi", repo_path=str(repo))
    assert client.post(BASE, json=request).status_code == 422
    response = client.post(BASE, json={**request, "default_branch": base})
    assert response.status_code == 201
    room = BASE + "/" + response.json()["summary"]["id"]
    (slot,) = dispatch(client, room, dict(slot_id="edit", task="x"))
    path = Path(slot["worktree_path"])
    git(path, "rm", "-qr", "gone")
    commit(path)
    url = room + "/slots/edit/diff"
    assert client.get(url, params=dict(path="gone")).status_code == 422
    assert "-one" in client.get(url, params=dict(path="gone/a")).json()["diff"]
    (path / "loop").symlink_to(path / "loop")
    assert client.get(url, params=dict(path="loop")).status_code == 422


def test_merge_conflict_leaves_state_and_refs_unchanged(client, room, repo):
    dispatch(client, room, dict(slot_id="one", task="one"))
    slots = dispatch(
        client, room, dict(slot_id="two", task="two", criteria_ids=["c2"]), revision=3
    )
    for slot in slots:
        path = Path(slot["worktree_path"])
        (path / "initial").write_text(slot["slot_id"])
        commit(path)
    revision = client.get(room).json()["state"]["revision"]
    response = client.post(
        room + "/slots/one/integrate", json=dict(expected_revision=revision)
    )
    before = response.json()["integrated_commit"]
    failed = client.post(
        room + "/slots/two/integrate", json=dict(expected_revision=revision + 1)
    )
    assert failed.status_code == 409
    assert git(repo, "rev-parse", "neko/proj/squad") == before
    info = client.get(room).json()["summary"]
    assert (
        info["revision"] == revision + 1 and info["criteria_progress"]["verified"] == 0
    )


def test_dispatch_rollback_on_stale_revision(client, room, repo, monkeypatch):
    original = module("git_workspace").prepare
    created = []

    def prepare(project, slot, cleanup):
        original(project, slot, cleanup)
        created.append(Path(slot["worktree_path"]))
        result = client.patch(
            room + "/state", json=dict(expected_revision=1, patch={"title": "new"})
        )
        assert result.status_code == 200

    monkeypatch.setattr(module("git_workspace"), "prepare", prepare)
    result = client.post(
        room + "/slots",
        json=dict(expected_revision=1, slots=[dict(slot_id="edit", task="x")]),
    )
    assert result.status_code == 409
    assert result.json()["detail"]["current"]["summary"]["title"] == "new"
    assert not created[0].exists()
    assert not git(repo, "branch", "--list", "neko/slot/*")
    assert not client.calls and not client.get(room).json()["slots"]


def test_dispatch_limits_cycle_and_failed_dependency(client, room):
    url = room + "/slots"
    too_many = [dict(slot_id=f"s{i}", task="x") for i in range(5)]
    assert (
        client.post(url, json=dict(expected_revision=1, slots=too_many)).status_code
        == 409
    )
    cycle = [
        dict(slot_id="a", task="x", depends_on=["b"]),
        dict(slot_id="b", task="x", depends_on=["a"]),
    ]
    assert (
        client.post(url, json=dict(expected_revision=1, slots=cycle)).status_code == 422
    )
    executor = client.port.executor

    async def failure(task, *args, **kwargs):
        if task["title"] == "a":
            return runners.RunnerResult(None, error=SECRET)
        return await executor(task, *args, **kwargs)

    client.port.executor = failure
    first, second = dispatch(
        client,
        room,
        dict(slot_id="a", task="x", continuity="clean"),
        dict(slot_id="b", task="x", continuity="clean", depends_on=["a"]),
    )
    assert first["activity"] == "failed" and SECRET not in first["receipt_summary"]
    assert second["activity"] == "waiting" and not client.calls
    assert (
        client.patch(
            room + "/state", json=dict(expected_revision=3, accept_slots=["a"])
        ).status_code
        == 200
    )
    wait_until(lambda: not module("runtime")._workers)
    assert [task["title"] for task in client.calls] == ["b"]


def test_default_runner_native_resume(client, room, repo, monkeypatch):
    from backend.runtime.adapters import RuntimeEvent

    turns = []

    async def stream(adapter, turn, settings, cancel):
        turns.append(turn)
        yield RuntimeEvent("session", "codex-session")
        for status in ("running", "done"):
            yield RuntimeEvent(
                "step",
                dict(
                    item_id="id",
                    kind="command",
                    title="test " + SECRET,
                    summary="pass",
                    status=status,
                    output_preview="private",
                ),
            )
        yield RuntimeEvent("delta", "answer")
        yield RuntimeEvent("done", None)

    client.port.executor = None
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(runners, "stream_with_web", stream)
    for prompt in ("first", "second"):
        client.post(room + "/messages", json=dict(text=prompt, request_id=str(uuid4())))
        wait_until(lambda: not module("runtime")._workers)
    assert [t.session_id for t in turns] == ["", "codex-session"]
    assert all(t.workdir == str(repo) and t.sandbox == "read-only" for t in turns)
    page = client.get(room + "/messages").json()
    assert page["thread_id"] == "codex-session"
    trace = page["messages"][-1]["activities"]
    assert [step for step in trace if step["kind"] != "progress"] == [
        dict(
            id="id",
            kind="command",
            name="command",
            title="test [已脱敏]",
            summary="pass",
            ok=True,
            pending=False,
        )
    ]
    assert [m["text"] for m in page["messages"]] == [
        "first",
        "answer",
        "second",
        "answer",
    ]


def test_gateway_auth_startup_shutdown_and_queue_recovery(monkeypatch, tmp_path, repo):
    from backend import app as web

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "TOKEN", "local-test")
    monkeypatch.setattr(manager, "BUILTINS", REPO / "plugins")
    entered = []

    async def execute(task, history, progress, cancel, **kwargs):
        entered.append(task["prompt"].splitlines()[0])
        if len(entered) == 1:
            await cancel.wait()
            raise asyncio.CancelledError
        return runners.RunnerResult("resumed")

    monkeypatch.setattr(web.app.state, "runtime_executor", execute, raising=False)
    headers = {"Authorization": "Bearer local-test"}
    with TestClient(web.app) as api:
        assert api.get(BASE).status_code == 401
        api.headers.update(headers)
        assert api.get(BASE).status_code == 404
        assert api.patch(
            PLUGIN + "/config", json={"config": {"copilot_bridge_enabled": False}}
        ).is_success
        assert api.post(PLUGIN + "/enable").json()["status"] == "active"
        previous = module("runtime")
        assert api.get(BASE).json() == {"items": []}
        room = api.post(BASE, json=dict(title="gateway", repo_path=str(repo))).json()
        url = BASE + "/" + room["summary"]["id"] + "/messages"
        for text in ["running", "queued"]:
            assert api.post(
                url, json=dict(text=text, request_id=str(uuid4()))
            ).is_success
            wait_until(lambda: entered)
    assert not previous._workers
    with TestClient(web.app, headers=headers) as api:
        wait_until(lambda: len(entered) == 2 and not module("runtime")._workers)
        assert entered == ["running", "queued"]
        page = api.get(url).json()
        assert page["run_state"] == "idle"
        assert [m["status"] for m in page["messages"]] == [
            "failed",
            "failed",
            "done",
            "done",
        ]
        assert page["messages"][-1]["text"] == "resumed"


def test_deleted_assignment_and_multiline_key_are_redacted(client, repo):
    old, new = "oldPwd84930XYZ", "newPwd84930XYZ"
    (repo / "config").write_text(
        f"PASSWORD={old}\n-----BEGIN PRIVATE KEY-----\ninside-key\n-----END PRIVATE KEY-----\n"
    )
    commit(repo)
    project = client.post(BASE, json=dict(title="rotate", repo_path=str(repo))).json()
    room = BASE + "/" + project["summary"]["id"]
    (slot,) = dispatch(client, room, dict(slot_id="rotate", task="x"))
    (Path(slot["worktree_path"]) / "config").write_text(f"PASSWORD={new}\n")
    diff = client.get(room + "/slots/rotate/diff", params={"path": "config"}).json()[
        "diff"
    ]
    assert "--- a/config" in diff and "+++ b/config" in diff and "@@ " in diff
    assert "-PASSWORD=[已脱敏]" in diff and "+PASSWORD=[已脱敏]" in diff
    assert not any(secret in diff for secret in (old, new, "inside-key"))


def test_clean_defaults_to_integration_not_original_checkout(client, repo):
    initial = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-qc", "release")
    (repo / "initial").write_text("release")
    release = commit(repo)
    git(repo, "switch", "-q", "main")
    room = (
        BASE
        + "/"
        + client.post(
            BASE,
            json=dict(title="clean", repo_path=str(repo), default_branch="release"),
        ).json()["summary"]["id"]
    )
    review, shared = dispatch(
        client,
        room,
        dict(slot_id="reader", task="read", continuity="clean"),
        dict(slot_id="shared", task="read", continuity="clean", workspace="shared"),
    )
    path = Path(review["worktree_path"])
    assert review["read_only"] and review["workspace"] == "worktree"
    assert (
        git(path, "rev-parse", "HEAD") == release
        and git(repo, "rev-parse", "HEAD") == initial
    )
    assert (path / "initial").read_text() == "release"
    assert shared["workspace"] == "shared" and shared["worktree_path"] is None
    assert {c["workdir"] for c in client.calls} == {str(path), str(repo)}


def test_steer_revision_rejects_unreviewed_head(client, room, repo):
    from threading import Event

    started, release = Event(), Event()
    (slot,) = dispatch(
        client, room, dict(slot_id="dev", task="write", criteria_ids=["c1"])
    )
    before = client.get(room).json()["state"]["revision"]
    assert before == 3

    async def change(task, *args, **kwargs):
        started.set()
        assert await asyncio.to_thread(release.wait, 5)
        path = Path(task["workdir"])
        (path / "initial").write_text("new commit")
        await asyncio.to_thread(commit, path)
        return runners.RunnerResult("changed")

    client.port.executor = change
    url = room + "/slots/dev"
    body = dict(text="change", request_id=str(uuid4()))
    assert not client.post(url + "/steer", json=body).json()["deduplicated"]
    try:
        assert started.wait(5)
        assert client.post(url + "/steer", json=body).json()["deduplicated"]
        assert client.get(BASE).json()["items"][0]["revision"] == before + 1
    finally:
        release.set()
    wait_until(lambda: not module("runtime")._workers)
    current = client.get(room).json()
    assert current["state"]["revision"] == before + 2
    assert current["slots"][0]["changed_files"][0]["path"] == "initial"
    for stale in (before, before + 1):
        result = client.post(url + "/integrate", json=dict(expected_revision=stale))
        assert (
            result.status_code == 409 and result.json()["detail"]["current"] == current
        )
    assert git(repo, "rev-parse", "main") == git(repo, "rev-parse", "neko/proj/squad")
    # Even identical line counts do not make a different commit reviewed.
    path = Path(slot["worktree_path"])
    (path / "initial").write_text("other commit")
    commit(path)
    result = client.post(url + "/integrate", json=dict(expected_revision=before + 2))
    assert (
        result.status_code == 409
        and result.json()["detail"]["current"]["state"]["revision"] > before + 2
    )


def test_late_runner_error_cannot_release_dependency_or_report_done(client, room):
    called = []

    async def late(task, *args, control, **kwargs):
        called.append(task["title"])
        await control.complete_turn(control.initial_message_id, "premature", "done")
        assert await control.pop_next() is None
        return runners.RunnerResult(None, error="failed " + SECRET)

    client.port.executor = late
    a, b = dispatch(
        client,
        room,
        dict(slot_id="build", task="t"),
        dict(slot_id="review", task="review", continuity="clean", depends_on=["build"]),
    )
    assert called == ["build"]
    assert (
        a["receipt_status"] == a["activity"] == "failed" and b["activity"] == "waiting"
    )
    assert "failed" in a["receipt_summary"] and SECRET not in a["receipt_summary"]
    with module("host").database() as db:
        assert [
            r[0]
            for r in db.execute(
                "SELECT status FROM project_messages WHERE slot_id='build'"
            )
        ] == ["failed", "failed"]
    assert [
        (e["status"], e["slot_id"])
        for e in client.published
        if e["type"] == "project_turn_done"
    ] == [("failed", "build")]
    assert SECRET not in str(client.published)
    client.post(room + "/messages", json=dict(text="x", request_id=str(uuid4())))
    wait_until(lambda: not module("runtime")._workers)
    assert [m["status"] for m in client.get(room + "/messages").json()["messages"]] == [
        "failed",
        "failed",
    ]
    assert (
        client.published[-1]["status"] == "failed"
        and client.published[-1]["slot_id"] is None
    )


def test_git_never_under_sqlite_writer_and_rollback_after_ref_cas(
    client, repo, monkeypatch
):
    original = module("git_workspace").git

    def checked(*args, **kwargs):
        with sqlite3.connect(
            module("host").ctx.data_dir / "projects.sqlite3", timeout=0
        ) as db:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
        return original(*args, **kwargs)

    monkeypatch.setattr(module("git_workspace"), "git", checked)
    creation = client.post(BASE, json=dict(title="locks", repo_path=str(repo)))
    assert creation.status_code == 201
    room = BASE + "/" + creation.json()["summary"]["id"]
    (slot,) = dispatch(client, room, dict(slot_id="one", task="x"))
    path = Path(slot["worktree_path"])
    (path / "initial").write_text("changed")
    tip = commit(path)
    rev = client.get(room).json()["state"]["revision"]
    ref = "neko/proj/locks"
    before = git(repo, "rev-parse", ref)
    original_integrate = module("git_workspace").integrate

    def racing(*args):
        original_integrate(*args)
        assert git(repo, "rev-parse", ref) == tip
        assert client.patch(
            room + "/state", json=dict(expected_revision=rev, patch=dict(title="race"))
        ).is_success

    monkeypatch.setattr(module("git_workspace"), "integrate", racing)
    response = client.post(
        room + "/slots/one/integrate", json=dict(expected_revision=rev)
    )
    assert (
        response.status_code == 409
        and response.json()["detail"]["current"]["summary"]["title"] == "race"
    )
    assert git(repo, "rev-parse", ref) == before
    monkeypatch.setattr(module("git_workspace"), "integrate", original_integrate)
    assert client.post(
        room + "/slots/one/integrate", json=dict(expected_revision=rev + 1)
    ).is_success
    assert git(repo, "rev-parse", ref) == tip


@pytest.mark.parametrize(
    ("a", "b", "conflict"),
    [
        ("src/**", "src/a.py", True),
        ("src/**", "src/**", True),
        ("src/*.ts", "src/a/b.ts", False),
        ("src/**/test*.py", "**/test_?.py", True),
        ("src/*/a", "src/*/b", False),
        ("src/a*.py", "src/b*.py", False),
        ("x/[a-c]", "x/[c-z]", True),
        ("x/[a-c]", "x/[d-z]", False),
        ("**/*.ts", "frontend/**", True),
        ("backend/**", "frontend/**", False),
        ("a/**/b", "a/b", True),
        ("src/*", "src2/*", False),
    ],
)
def test_touch_intersection(client, a, b, conflict):
    overlap = module("touches").overlap

    assert overlap(a, b) is overlap(b, a) is conflict


def test_overlapping_writers_rejected_before_checkout(client, room, repo):
    for paths in (["src/a.py"], ["src/**"], ["**/*.py"], []):
        result = client.post(
            room + "/slots",
            json=dict(
                expected_revision=1,
                slots=[
                    dict(slot_id="a", task="x", touches=["src/**"]),
                    dict(slot_id="b", task="x", touches=paths),
                ],
            ),
        )
        assert result.status_code == 409 and "重叠" in result.json()["detail"]
    assert not client.calls and not git(repo, "branch", "--list", "neko/slot/*")


@pytest.fixture
def codex_dirs(tmp_path, monkeypatch):
    squads = tmp_path / ".codex-squad/squads-v2"
    home = tmp_path / ".codex"
    squads.mkdir(parents=True)
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("NEKO_CODEX_SQUADS_DIR", str(squads))
    return squads, home


def native(role, text, **kwargs):
    return dict(
        type="response_item",
        timestamp="2026-12-01T00:00:00Z",
        payload=dict(
            type="message",
            role=role,
            content=[
                dict(type="input_text" if role == "user" else "output_text", text=text)
            ],
            **kwargs,
        ),
    )


def rollout(home, thread, *items, archive=False):
    root = home / ("archived_sessions" if archive else "sessions") / "2026/12/01"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"rollout-2026-12-01T10-00-00-{thread}.jsonl"
    with path.open("a") as f:
        for item in items:
            f.write(json.dumps(item) + "\n")
    return path


def test_rollout_hydration_incremental_and_rotation(
    client, codex_dirs, tmp_path, monkeypatch
):
    from uuid import NAMESPACE_URL, uuid5

    _, home = codex_dirs
    thread = str(uuid4())
    project = client.post(
        BASE,
        json=dict(
            title="umbrella",
            repo_path=str(tmp_path),
            default_branch="",
            anchor_thread_id=thread,
        ),
    ).json()
    pid = project["summary"]["id"]
    url = BASE + "/" + pid + "/messages"
    rollout(home, thread, native("user", "old"), archive=True)
    path = rollout(
        home,
        thread,
        dict(
            type="event_msg",
            payload=dict(type="message", role="assistant", content="skip"),
        ),
        native("developer", "skip"),
        native("user", "# AGENTS.md instructions for /here"),
        native("user", "<environment_context>skip</environment_context>"),
        native("user", "[Squad Notice] raw JSON"),
        native("assistant", "skip", phase="commentary"),
        native("assistant", "skip", phase="analysis"),
        native(
            "user",
            "# AGENTS.md instructions for /here\n## My request:\n<image x='1'>\nskip\n</image>真实请求",
            id="u1",
        ),
        native("assistant", "answer " + SECRET, phase="final_answer", id="a1"),
        native("assistant", "end"),
    )
    rows = client.get(url).json()["messages"]
    assert [m["text"] for m in rows] == ["真实请求", "answer [已脱敏]", "end"]
    assert [m["request_id"] for m in rows] == [
        str(uuid5(NAMESPACE_URL, f"codex-rollout:{thread}:{x}"))
        for x in ["u1", "a1", 3]
    ]
    assert rows[0]["created_at"] == "2026-12-01T00:00:00Z"
    assert "_rollouts" not in client.get(BASE).text
    seen = []
    original = module("codex_sync").extract

    def trace(item):
        seen.append(item)
        return original(item)

    monkeypatch.setattr(module("codex_sync"), "extract", trace)
    assert client.get(url).json()["messages"] == rows and not seen
    size = path.stat().st_size
    with path.open("a") as f:
        f.write('{"type":"response_item",')
    assert client.get(url).json()["messages"] == rows and not seen
    assert module("store").read(pid)["_rollouts"][""]["offset"] == size
    with path.open("a") as f:
        f.write('"payload":' + json.dumps(native("user", "more")["payload"]) + "}\n")
    assert [m["text"] for m in client.get(url).json()["messages"]] == [
        m["text"] for m in rows
    ] + ["more"]
    assert len(seen) == 1
    path.unlink()
    archive = rollout(
        home, thread, native("assistant", "answer " + SECRET, id="a1"), archive=True
    )
    assert [m["text"] for m in client.get(url).json()["messages"]][-1] == "old"
    archive.write_text(json.dumps(native("assistant", "new", id="a2")))
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: client.get(url).json()["messages"], range(3)))
    assert all(len(row) == 6 and row[-1]["text"] == "new" for row in results)
    with module("host").database() as db:
        assert SECRET not in str(
            [tuple(row) for row in db.execute("SELECT * FROM project_messages")]
        )


def test_native_echo_keeps_gateway_request_id(client, codex_dirs, room):
    _, home = codex_dirs
    url = room + "/messages"
    rid = str(uuid4())
    assert client.post(url, json=dict(text="go", request_id=rid)).is_success
    wait_until(lambda: not module("runtime")._workers)
    thread = client.get(url).json()["thread_id"]
    rollout(
        home,
        thread,
        native("user", client.calls[0]["prompt"]),
        native("assistant", "开始\n" + SECRET),
        native("user", "go"),
    )
    items = client.get(url).json()["messages"]
    assert len(items) == 3
    assert [m["request_id"] for m in items[:2]] == [rid, rid]
    assert items[-1]["request_id"] != rid


@pytest.fixture
def umbrella(tmp_path, repo):
    parent = tmp_path / "Mix Code"
    parent.mkdir()
    result = []
    for name in ["web", "api"]:
        path = parent / name
        git(parent, "clone", "-q", str(repo), name)
        git(path, "config", "user.name", "Test")
        git(path, "config", "user.email", "test@example.invalid")
        git(path, "config", "commit.gpgsign", "false")
        git(path, "branch", "integration", "main")
        result.append(path)
    return parent, *result


def test_multi_repo_dispatch_and_external_registration(client, umbrella, tmp_path):
    parent, web, api = umbrella
    detail = client.post(BASE, json=dict(title="multi", repo_path=str(parent))).json()
    summary = detail["summary"]
    assert summary["default_branch"] == "" and summary["integration_branch"] is None
    room = BASE + "/" + summary["id"]
    path = tmp_path / "external"
    git(web, "worktree", "add", "-qb", "existing", str(path), "integration")
    (path / "initial").write_text("existing")
    tip = commit(path)
    inode = path.stat().st_ino
    spec = dict(
        slot_id="web",
        task="check",
        repo_path=str(web),
        integration_branch="integration",
        touches=["initial"],
        branch="existing",
        worktree_path=str(path),
    )

    def post(*slots):
        return client.post(room + "/slots", json=dict(expected_revision=1, slots=slots))

    alias = tmp_path / "alias"
    alias.symlink_to(path, target_is_directory=True)
    for override in [
        dict(repo_path=str(api)),
        dict(branch="main"),
        dict(worktree_path=str(alias)),
        dict(worktree_path=str(web)),
        dict(worktree_path=str(path / ".." / "external")),
    ]:
        assert post({**spec, **override}).status_code == 422
    second = dict(
        slot_id="api",
        task="develop",
        repo_path=str(api),
        integration_branch="integration",
        touches=["initial"],
    )
    assert post(spec, {**second, "repo_path": str(web)}).status_code == 409
    assert post(spec, {**second, "integration_branch": "missing"}).status_code == 409
    assert path.stat().st_ino == inode and git(web, "rev-parse", "existing") == tip
    first, other = dispatch(client, room, spec, second)
    assert Path(first["worktree_path"]) == path
    assert (
        other["repo_path"] == str(api) and other["integration_branch"] == "integration"
    )
    assert {c["workdir"] for c in client.calls} == {str(path), other["worktree_path"]}
    result = client.get(room + "/slots/web/diff", params=dict(path="initial"))
    assert "+existing" in result.json()["diff"]
    rev = client.get(room).json()["state"]["revision"]
    assert client.post(
        room + "/slots/web/integrate", json=dict(expected_revision=rev)
    ).is_success
    assert git(web, "rev-parse", "integration") == tip
    assert git(api, "rev-parse", "integration") == git(api, "rev-parse", "main") != tip
    assert path.stat().st_ino == inode and git(web, "rev-parse", "existing") == tip
    git(path, "switch", "-qc", "other")
    assert client.get(
        room + "/slots/web/diff", params=dict(path="initial")
    ).status_code in (409, 422)


IMPORT = BASE + "/codex-import"


def write_squad(squads, repo, pid, thread, **fields):
    folder = squads / pid
    folder.mkdir(exist_ok=True)
    data = dict(
        state=dict(
            schemaVersion=2,
            squadId=pid,
            revision=12,
            title="Workspace " + SECRET,
            intent="build",
            invariants=["x"],
            contracts=["C"],
            criteria=[
                dict(id="c1", text="work"),
                dict(
                    id="c2", text="done", verifiedAt=1710000000000, verifiedBy="review"
                ),
            ],
            activeGate=dict(
                id="g",
                kind="design",
                title="Decision",
                question="?",
                status="open",
                recommendedOptionId="a",
                options=[dict(id="a", label="Go")],
            ),
            openBlockers=[
                dict(id="b", slotId="web", summary="blocker", createdAt=1710000000000)
            ],
        ),
        anchorThreadId=thread,
        cwd=str(repo),
        updatedAt=1750000000000,
        **fields,
    )
    path = folder / "state.json"
    path.write_text(json.dumps(data))
    return path


def test_candidates_selection_archive_fallback_and_idempotency(
    client, codex_dirs, repo, monkeypatch, tmp_path
):
    squads, home = codex_dirs
    for pid in ["live", "closed", "history", "missing"]:
        write_squad(
            squads,
            repo,
            pid,
            "thread-" + pid,
            status="closed" if pid == "closed" else "active",
        )
        if pid != "missing":
            rollout(
                home, "thread-" + pid, native("user", pid), archive=pid == "history"
            )
    (squads / "bogus").mkdir()
    (squads / "bogus/state.json").write_text("invalid")
    (squads / "linked").symlink_to(squads / "live", target_is_directory=True)
    assert client.post(IMPORT, json=dict(squad_ids=["../live"])).status_code == 422
    candidates = client.get(BASE + "/codex-candidates")
    assert SECRET not in candidates.text
    assert candidates.json()["source_dir"] == str(squads)
    assert {
        i["squad_id"]: i["live_in_codex"] for i in candidates.json()["items"]
    } == dict(live=True, closed=False, history=False, missing=False)
    assert not client.post(IMPORT, json={"squad_ids": []}).json()["items"]
    assert client.post(IMPORT, json={}).json()["project_ids"] == ["live"]
    archived = client.post(
        IMPORT,
        json=dict(squad_ids=["history", "closed"], include_archived_as_archived=True),
    ).json()
    assert archived["imported_count"] == 2 and all(
        i["archived_at"] for i in archived["items"]
    )
    assert (
        client.get(BASE + "/history/messages").json()["messages"][0]["text"]
        == "history"
    )
    assert client.post(
        IMPORT, json=dict(only_live=False, squad_ids=["missing"])
    ).json()["items"][0]["archived_at"]
    assert len(client.get(BASE).json()["items"]) == 1
    assert len(client.get(BASE + "?include_archived=true").json()["items"]) == 4
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("NEKO_CODEX_SQUADS_DIR")
    squads = squads.rename(home / "squads-v2")
    defaults = client.get(BASE + "/codex-candidates").json()
    assert defaults["source_dir"] == str(squads)
    assert len(defaults["items"]) == 4
    assert all(i["already_imported"] for i in defaults["items"])
    source = squads / "live/state.json"
    data = json.loads(source.read_text())
    data["state"].update(title="revised", revision=13)
    source.write_text(json.dumps(data))
    result = client.post(IMPORT, json={}).json()
    assert result["updated_count"] == 1 and result["items"][0]["title"] == "revised"
    assert client.patch(
        BASE + "/live/state", json=dict(expected_revision=13, patch=dict(title="local"))
    ).is_success
    assert client.post(IMPORT, json={}).json()["items"][0]["title"] == "local"
    assert len(client.get(BASE + "/live/messages").json()["messages"]) == 1


def test_import_squad_and_integrate_checked_out_target(
    client, umbrella, codex_dirs, monkeypatch
):
    squads, home = codex_dirs
    parent, web, api = umbrella
    pid, thread = str(uuid4()), str(uuid4())
    folder = squads / pid
    slots = []
    integrations = {}
    for repo in (web, api):
        name = repo.name
        role = folder / "roles" / name
        target = folder / "integrations" / name
        git(repo, "worktree", "add", "-q", str(target), "integration")
        git(repo, "worktree", "add", "-qb", "role/" + name, str(role), "main")
        base = git(repo, "rev-parse", "main")
        integrations[name] = dict(
            source=str(repo), branch="integration", worktreePath=str(target)
        )
        slots.append(
            dict(
                slotId=name,
                repoKey=name,
                repo=dict(source=str(repo)),
                baseSha=base,
                worktreePath=str(role),
                branch="role/" + name,
                threadId="native-" + name,
                touches=["initial"],
                forbid=["other", ".codex-squad/**"],
                rounds=[
                    dict(stage="running", goal="old"),
                    dict(
                        stage="integrated" if name == "api" else "delivered",
                        criteriaIds=["c1"],
                        goal="current",
                        result=dict(status="done", summary="ready " + SECRET),
                    ),
                ],
            )
        )
    slots.append(dict(slotId="retired", retired=True))
    source = write_squad(
        squads, parent, pid, thread, slots=slots, integrations=integrations
    )
    before = source.read_bytes()
    rollout(home, thread, native("user", "anchor"))
    rollout(home, "native-web", native("assistant", "member"))
    role = folder / "roles/web"
    target = folder / "integrations/web"
    (role / "initial").write_text("changed\n")
    tip = commit(role)
    for path in (role, target):
        (path / ".codex-squad").mkdir()
        (path / ".codex-squad/brief.md").write_text("brief")
        (path / ".codex-squad/result.md").write_text("result")
    original = (role.stat().st_ino, target.stat().st_ino)
    assert client.get(BASE + "/codex-candidates").json()["items"][0]["slot_count"] == 2
    for iteration in range(2):
        response = client.post(IMPORT, json=dict(squad_ids=[pid]))
        assert response.is_success and SECRET not in response.text, response.text
        result = response.json()
        assert (
            result["project_ids"] == [pid]
            and result["imported_count"] == 1 - iteration
            and result["updated_count"] == iteration
        )
    room = BASE + "/" + pid
    detail = client.get(room).json()
    assert detail["summary"]["anchor_thread_id"] == thread and detail["summary"][
        "repo_path"
    ] == str(parent)
    assert detail["summary"]["integration_branch"] is None
    state = detail["state"]
    assert (
        state["revision"] == 12 and state["active_gate"]["recommended_option_id"] == "a"
    )
    assert (
        state["open_blockers"][0]["slot_id"] == "web"
        and state["criteria"][1]["verified_by"] == "review"
    )
    first, second = detail["slots"]
    assert (
        first["stage"] == "delivered"
        and first["goal"] == "current"
        and first["receipt_status"] == "done"
    )
    assert (
        first["changed_files"][0]["path"] == "initial"
        and second["stage"] == "integrated"
    )
    assert (
        first["repo_path"] == str(web) and first["integration_branch"] == "integration"
    )
    assert first["dirty_count"] == 0
    assert not first["outside_touches"] and not first["forbid_violations"]
    assert [f["path"] for f in first["changed_files"]] == ["initial"]
    assert SECRET not in str(detail)
    rollout(home, "native-web", native("user", "member-2"))
    assert [m["text"] for m in client.get(room + "/messages").json()["messages"]] == [
        "anchor"
    ]
    with module("host").database() as db:
        assert [
            row[0]
            for row in db.execute(
                "SELECT text FROM project_messages WHERE slot_id='web' ORDER BY id"
            )
        ] == ["member", "member-2"]
        assert SECRET not in db.execute("SELECT document FROM projects").fetchone()[0]
    slot = room + "/slots/web"
    assert (
        "+changed"
        in client.get(slot + "/diff", params={"path": "initial"}).json()["diff"]
    )
    assert (
        client.get(slot + "/diff", params={"path": "../api/initial"}).status_code == 422
    )
    (target / "uncommitted").write_text("keep")
    assert (
        client.post(slot + "/integrate", json=dict(expected_revision=12)).status_code
        == 409
    )
    assert (target / "uncommitted").read_text() == "keep"
    (target / "uncommitted").unlink()
    integrate = module("git_workspace").integrate

    def race(*args):
        integrate(*args)
        assert git(target, "rev-parse", "HEAD") == tip
        assert client.patch(
            room + "/state",
            json=dict(expected_revision=12, patch=dict(title="updated")),
        ).is_success

    with monkeypatch.context() as patch:
        patch.setattr(module("git_workspace"), "integrate", race)
        assert (
            client.post(
                slot + "/integrate", json=dict(expected_revision=12)
            ).status_code
            == 409
        )
    assert git(target, "rev-parse", "HEAD") == git(web, "rev-parse", "main")
    assert git(target, "status", "--porcelain") == "?? .codex-squad/"
    assert (target / "initial").read_text() == "base\n"
    merged = client.post(slot + "/integrate", json=dict(expected_revision=13))
    assert merged.is_success, merged.text
    assert merged.json()["integrated_commit"] == tip
    assert (
        git(target, "rev-parse", "HEAD") == tip
        and (target / "initial").read_text() == "changed\n"
    )
    assert git(api, "rev-parse", "integration") == git(api, "rev-parse", "main") != tip
    assert git(target, "status", "--porcelain") == "?? .codex-squad/"
    assert client.get(room).json()["summary"]["title"] == "updated"
    assert source.read_bytes() == before
    assert client.delete(room).json() == {"ok": True, "deleted_id": pid}
    for path in (role, target):
        assert git(path, "rev-parse", "HEAD") == tip
        assert (path / ".codex-squad/brief.md").read_text() == "brief"
        assert (path / ".codex-squad/result.md").read_text() == "result"
    assert (
        source.read_bytes() == before
        and (role.stat().st_ino, target.stat().st_ino) == original
    )


def test_settled_slots_do_not_drive_pulse_or_attention(client, room):
    project = module("store").read(room.split("/")[-1])
    assert module("store").CLOSED == {"integrated", "retired"}
    for stage in ("accepted", "superseded", "planned", "integrated", "retired"):
        project["slots"].append(
            dict(
                slot_id=stage,
                handle=stage,
                stage=stage,
                activity="failed",
                outside_touches=["bad"],
                forbid_violations=["worse"],
            )
        )
    detail = module("store").detail(project)
    assert len(detail["slots"]) == 5
    assert detail["summary"]["slot_pulse"] == []
    assert detail["summary"]["lifecycle"] == "idle"
    assert not detail["summary"]["attention_summary"]
    project["slots"].append(
        dict(
            slot_id="dev",
            handle="dev",
            stage="quiescent",
            activity="waiting",
            outside_touches=[],
            forbid_violations=[],
        )
    )
    summary = module("store").summary(project)
    assert summary["lifecycle"] == "exception" and "dev" in summary["attention_summary"]
    assert [s["slot_id"] for s in summary["slot_pulse"]] == ["dev"]
    dev = project["slots"][-1]
    dev.update(
        activity="quiescent",
        outside_touches=[".codex-squad/brief.md"],
        forbid_violations=[".codex-squad/result.md"],
    )
    assert module("store").summary(project)["lifecycle"] == "idle"
    dev["outside_touches"].append("src/.codex-squad/file")
    assert module("store").summary(project)["lifecycle"] == "exception"
    project["slots"].pop()
    project["state"]["open_blockers"] = [dict(summary="decision")]
    assert module("store").summary(project)["attention_summary"] == "decision"


def test_relay_exclusion_and_accepted_slot_still_integrates(client, room, repo):
    (slot,) = dispatch(
        client,
        room,
        dict(
            slot_id="dev",
            task="x",
            touches=["initial"],
            forbid=[".codex-squad", ".codex-squad/**"],
        ),
    )
    path = Path(slot["worktree_path"])
    (path / ".codex-squad").write_text("relay")
    assert not module("git_workspace").status(path)
    (path / ".codex-squad").unlink()
    (path / ".codex-squad").mkdir()
    (path / ".codex-squad/result.md").write_text("relay")
    git(path, "add", ".codex-squad")
    assert not module("git_workspace").stats(path, "HEAD")
    assert not module("git_workspace").status(path)
    git(path, "restore", "--staged", ".codex-squad")
    (path / "initial").write_text("updated")
    git(path, "add", "initial")
    git(path, "commit", "-qm", "work")
    (path / ".codex-squad-extra").write_text("real")
    assert module("git_workspace").status(path) == ["?? .codex-squad-extra"]
    dirty = client.get(room).json()
    assert dirty["slots"][0]["dirty_count"] == 1
    assert dirty["slots"][0]["outside_touches"] == [".codex-squad-extra"]
    url = room + "/slots/dev/integrate"
    assert (
        client.post(
            url, json=dict(expected_revision=dirty["state"]["revision"])
        ).status_code
        == 409
    )
    (path / ".codex-squad-extra").unlink()
    rev = client.get(room).json()["state"]["revision"]
    accepted = client.patch(
        room + "/state", json=dict(expected_revision=rev, accept_slots=["dev"])
    ).json()
    assert (
        not accepted["summary"]["slot_pulse"]
        and accepted["slots"][0]["stage"] == "accepted"
    )
    result = client.post(url, json=dict(expected_revision=rev + 1))
    assert result.is_success, result.text
    assert result.json()["changed_files"] == ["initial"]
    assert git(repo, "show", "neko/proj/squad:initial") == "updated"
    assert (path / ".codex-squad/result.md").read_text() == "relay"


@pytest.mark.parametrize("slot", [False, True])
def test_delete_refuses_live_turns(client, room, slot):
    from threading import Event

    started, finish = Event(), Event()

    async def execute(*args, **kwargs):
        started.set()
        await asyncio.to_thread(finish.wait, 10)
        return runners.RunnerResult("done")

    client.port.executor = execute
    if slot:
        sent = client.post(
            room + "/slots",
            json=dict(expected_revision=1, slots=[dict(slot_id="live", task="go")]),
        )
    else:
        sent = client.post(
            room + "/messages", json=dict(text="go", request_id=str(uuid4()))
        )
    try:
        assert sent.is_success and started.wait(5)
        assert client.delete(room).status_code == 409
        assert client.get(BASE).json()["items"][0]["lifecycle"] == "active"
        with module("host").database() as db:
            assert (
                db.execute("SELECT count(*) FROM project_messages").fetchone()[0] == 2
            )
        assert not any(e.get("lifecycle") == "archived" for e in client.published)
    finally:
        finish.set()
    wait_until(lambda: not module("runtime")._workers)


def test_delete_removes_only_managed_assets_and_messages(client, room, repo):
    pid = room.split("/")[-1]
    base = git(repo, "rev-parse", "HEAD")
    (repo / "mine").write_text("keep")
    git(repo, "branch", "neko/slot/squad/other")
    (slot,) = dispatch(client, room, dict(slot_id="dev", task="work"))
    path = Path(slot["worktree_path"])
    (path / "generated").write_text("artifact")
    assert client.post(
        room + "/messages", json=dict(text="hi", request_id=str(uuid4()))
    ).is_success
    wait_until(lambda: not module("runtime")._workers)
    with module("host").database() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM project_messages WHERE project_id=?", (pid,)
            ).fetchone()[0]
            == 4
        )
    assert client.patch(
        room + "/state", json=dict(expected_revision=3, archive=True)
    ).is_success
    client.published.clear()
    assert client.delete(room).json() == dict(ok=True, deleted_id=pid)
    assert client.published == [
        dict(
            type="project_updated",
            id=ID,
            project_id=pid,
            slot_id=None,
            revision=5,
            lifecycle="archived",
        )
    ]
    assert client.get(room).status_code == client.delete(room).status_code == 404
    assert not client.get(BASE + "?include_archived=true").json()["items"]
    with module("host").database() as db:
        for table in ("projects", "project_messages"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert not path.exists() and str(path) not in git(
        repo, "worktree", "list", "--porcelain"
    )
    assert not path.parent.exists()
    assert not git(repo, "branch", "--list", slot["branch"], "neko/proj/squad")
    assert (
        git(repo, "rev-parse", "neko/slot/squad/other")
        == base
        == git(repo, "rev-parse", "HEAD")
    )
    assert (repo / "mine").read_text() == "keep"


def test_delete_protects_external_checkout_and_replaced_managed_path(
    client, room, repo, tmp_path
):
    external = tmp_path / ".codex-squad/roles/adopted"
    branch = "neko/slot/squad/adopted"
    git(repo, "worktree", "add", "-qb", branch, str(external), "main")
    (external / "mine").write_text("keep")
    _, managed = dispatch(
        client,
        room,
        dict(
            slot_id="adopted",
            task="x",
            worktree_path=str(external),
            branch=branch,
            touches=["mine"],
        ),
        dict(slot_id="managed", task="y", touches=["other"]),
    )
    path = Path(managed["worktree_path"])
    path.rename(path.with_name("moved"))
    path.symlink_to(external, target_is_directory=True)
    git(repo, "switch", "-q", "neko/proj/squad")
    assert client.delete(room).is_success
    assert path.is_symlink() and (external / "mine").read_text() == "keep"
    assert git(external, "branch", "--show-current") == branch
    assert git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", "neko/proj/squad")


def test_delete_import_never_drops_matching_integration_name(client, codex_dirs, repo):
    squads, home = codex_dirs
    name = "neko/proj/codex-local"
    git(repo, "branch", name)
    write_squad(
        squads,
        repo,
        "local",
        "anchor",
        integrations={"key": dict(source=str(repo), branch=name)},
    )
    rollout(home, "anchor", native("user", "hi"))
    result = client.post(IMPORT, json={}).json()
    assert result["items"][0]["integration_branch"] == name
    assert client.delete(BASE + "/local").is_success
    assert git(repo, "rev-parse", name) == git(repo, "rev-parse", "main")


def test_delete_leaves_nested_repository_intact(client, room, repo):
    (slot,) = dispatch(client, room, dict(slot_id="dev", task="work"))
    worktree = Path(slot["worktree_path"])
    nested = worktree / "local"
    git(worktree, "init", "-q", str(nested))
    (nested / "mine").write_text("keep")
    assert client.delete(room).is_success
    assert (nested / ".git").is_dir() and (nested / "mine").read_text() == "keep"
    assert git(repo, "rev-parse", slot["branch"]) == git(repo, "rev-parse", "main")


SYNC = BASE + "/codex-sync"


@pytest.fixture
def live(codex_dirs, repo):
    squads, home = codex_dirs
    source = write_squad(
        squads,
        repo,
        "desk",
        "desktop",
        status="active",
        slots=[
            dict(
                slotId="web",
                continuity="clean",
                threadId="member",
                rounds=[dict(round=1, stage="delivered", goal="first")],
            )
        ],
    )
    rollout(home, "desktop", native("user", "initial"))
    rollout(home, "member", native("assistant", "review"))
    return source


def sync_desktop(client, *ids):
    result = client.post(SYNC, json={"squad_ids": list(ids) if ids else None})
    assert result.is_success, result.text
    assert result.json()["ok"] is True
    return result.json()["synced_ids"]


def test_desktop_sidebar_hidden_ids_follow_archive_delete_and_reimport(
    client, room, live, monkeypatch
):
    pid = room.rsplit("/", 1)[1]
    assert sync_desktop(client) == ["desk"]
    url = BASE + "/desktop-sidebar"
    initial = client.get(url).json()
    assert initial["hidden_ids"] == []
    projections = {p["id"]: p for p in initial["projects"]}
    assert set(projections) == {pid, "desk"}

    assert client.patch(
        room + "/state", json=dict(expected_revision=1, archive=True)
    ).is_success
    assert client.get(url).json() == {
        "projects": [projections["desk"]],
        "hidden_ids": [pid],
        "hidden_thread_ids": ["member"],
    }
    assert client.delete(BASE + "/desk").is_success
    with monkeypatch.context() as patch:
        patch.setattr(
            module("git_workspace"),
            "git",
            lambda *a, **kw: pytest.fail("Git in sidebar"),
        )
        patch.setattr(
            module("codex_sync"), "auto_sync", lambda: pytest.fail("Sync in sidebar")
        )
        assert client.get(url).json() == {
            "projects": [],
            "hidden_ids": sorted([pid, "desk"]),
            "hidden_thread_ids": [],
        }

    assert client.patch(
        room + "/state", json=dict(expected_revision=2, archive=False)
    ).is_success
    assert client.get(url).json() == {
        "projects": [projections[pid]],
        "hidden_ids": ["desk"],
        "hidden_thread_ids": [],
    }
    assert client.post(IMPORT, json=dict(squad_ids=["desk"])).is_success
    restored = client.get(url).json()
    assert restored["hidden_ids"] == []
    assert {p["id"]: p for p in restored["projects"]} == projections


def test_desktop_sidebar_deduplicates_hidden_ids(client, room):
    pid = room.rsplit("/", 1)[1]
    assert client.patch(
        room + "/state", json=dict(expected_revision=1, archive=True)
    ).is_success
    with module("host").database() as db:
        db.execute(
            "INSERT INTO project_tombstones(id, source_revision, deleted_at) VALUES(?,?,?)",
            (pid, 2, module("store").now()),
        )
    assert client.get(BASE + "/desktop-sidebar").json() == {
        "projects": [],
        "hidden_ids": [pid],
        "hidden_thread_ids": [],
    }


def test_live_sync_routing_and_rollout_only_changes(client, live, codex_dirs):
    _, home = codex_dirs
    assert client.post(SYNC, json={"squad_ids": ["../desk"]}).status_code == 422
    assert client.post(SYNC, json={"squad_ids": []}).json() == dict(
        ok=True, synced_ids=[]
    )
    assert not sync_desktop(client, "other")
    assert client.post(SYNC).json() == dict(ok=True, synced_ids=["desk"])
    assert not sync_desktop(client)
    assert (
        len(client.published) == 1 and client.published[0]["type"] == "project_updated"
    )
    rollout(home, "desktop", native("assistant", "new answer"))
    assert sync_desktop(client, "desk") == ["desk"]
    assert [
        m["text"] for m in client.get(BASE + "/desk/messages").json()["messages"]
    ] == ["initial", "new answer"]
    assert not sync_desktop(client)
    assert len(client.published) == 2
    assert module("store").read("desk")["state"]["revision"] == 12


def test_live_auto_discovery_ttl_and_no_git(
    client, live, repo, codex_dirs, monkeypatch
):
    squads, home = codex_dirs
    ticks = [10.0]
    monkeypatch.setattr(module("codex_sync"), "monotonic", lambda: ticks[0])
    data = json.loads(live.read_text())
    data["slots"].append(
        dict(
            slotId="dev",
            workspace="worktree",
            repo=dict(source=str(repo)),
            branch="worker",
            worktreePath=str(squads / "desk" / "roles/dev"),
            baseSha=git(repo, "rev-parse", "HEAD"),
            rounds=[dict(stage="running")],
        )
    )
    live.write_text(json.dumps(data))
    monkeypatch.setattr(
        module("git_workspace"),
        "git",
        lambda *a, **kw: pytest.fail("Git in project list"),
    )

    def ids():
        return {i["id"] for i in client.get(BASE).json()["items"]}

    assert ids() == {"desk"}
    write_squad(squads, repo, "second", "second-thread")
    rollout(home, "second-thread", native("user", "hi"))
    ticks[0] += 1.49
    assert ids() == {"desk"}
    ticks[0] += 0.01
    assert ids() == {"desk", "second"}
    with monkeypatch.context() as patch:
        patch.setattr(
            module("codex_sync"),
            "discover",
            lambda *a: pytest.fail("reparsed unchanged directories"),
        )
        ticks[0] += 2
        assert ids() == {"desk", "second"}
    data["state"].update(revision=13, title="new title")
    live.write_text(json.dumps(data))
    ticks[0] += 2
    assert ids() == {"desk", "second"}
    assert module("store").read("desk")["title"] == "new title"
    assert not sync_desktop(client)


def test_live_tombstone_revision_and_explicit_reimport(client, live, room):
    assert sync_desktop(client) == ["desk"]
    # Local edits do not advance the desktop source revision.
    assert client.patch(
        BASE + "/desk/state", json=dict(expected_revision=12, patch=dict(title="local"))
    ).is_success
    assert client.delete(BASE + "/desk").is_success
    assert client.delete(room).is_success
    with module("host").database() as db:
        ensure_schema(db)
        (tomb,) = db.execute("SELECT * FROM project_tombstones").fetchall()
        assert (
            tomb["id"] == "desk"
            and tomb["source_revision"] == 12
            and tomb["deleted_at"]
        )
    assert not client.get(BASE).json()["items"]
    assert not sync_desktop(client, "desk")
    assert not client.post(IMPORT, json={}).json()["project_ids"]
    data = json.loads(live.read_text())
    data["state"]["revision"] = 13
    live.write_text(json.dumps(data))
    assert sync_desktop(client) == ["desk"]
    with module("host").database() as db:
        assert not db.execute("SELECT * FROM project_tombstones").fetchall()
    assert client.delete(BASE + "/desk").is_success
    assert (
        client.post(IMPORT, json=dict(squad_ids=["desk"])).json()["imported_count"] == 1
    )
    with module("host").database() as db:
        assert not db.execute("SELECT * FROM project_tombstones").fetchall()
    assert len(client.get(BASE + "/desk/messages").json()["messages"]) == 1


def test_imported_state_changes_are_local(client, live):
    sync_desktop(client)
    before = live.read_bytes()
    url = BASE + "/desk/state"
    result = client.patch(
        url,
        json=dict(
            expected_revision=12,
            patch=dict(title="New " + SECRET, intent="Ship"),
            resolve_gate=dict(id="g", status="approved", resolution_text="go " + SECRET),
            verify_criteria=["c1"],
            accept_slots=["web"],
        ),
    )
    assert result.is_success, result.text
    current = module("store").read("desk")
    assert current["state"]["revision"] == 13
    assert current["_source_revision"] == current["_import_revision"] == 12
    assert current["title"] == "New [已脱敏]"
    assert current["state"]["intent"] == "Ship"
    assert current["state"]["criteria"][0]["verified_by"] == "user"
    assert current["state"]["active_gate"]["resolution_text"] == "go [已脱敏]"
    assert current["slots"][0]["stage"] == "accepted"
    assert not sync_desktop(client)
    assert client.patch(url, json=dict(expected_revision=13, archive=True, retire_slots=["web"])).is_success
    assert client.patch(url, json=dict(expected_revision=14, archive=False)).is_success
    assert live.read_bytes() == before and not live.with_name("STATE.md").exists()


@pytest.mark.parametrize("change", ["running", "gate"])
def test_live_archive_requires_newer_active_source(client, live, change):
    sync_desktop(client)
    assert client.patch(
        BASE + "/desk/state", json=dict(expected_revision=12, archive=True)
    ).is_success
    archived = module("store").read("desk")["archived_at"]
    data = json.loads(live.read_text())
    data.update(status="active", updatedAt=data["updatedAt"] + 1)
    live.write_text(json.dumps(data))
    sync_desktop(client)
    assert module("store").read("desk")["archived_at"] == archived
    data["state"].update(revision=14, title="minor")
    live.write_text(json.dumps(data))
    sync_desktop(client)
    assert module("store").read("desk")["archived_at"] == archived
    data["state"]["revision"] = 15
    if change == "running":
        data["slots"][0]["rounds"].append(dict(round=2, stage="running", goal="resume"))
    else:
        data["state"]["activeGate"].update(id="new", question="ship?")
    live.write_text(json.dumps(data))
    assert sync_desktop(client) == ["desk"]
    assert module("store").read("desk")["archived_at"] is None


def test_local_resolution_without_source_and_new_round_is_merged(client, live, codex_dirs):
    _, home = codex_dirs
    sync_desktop(client)
    paused = live.rename(live.with_name("paused"))
    request = dict(
        expected_revision=12,
        resolve_gate=dict(id="g", status="approved"),
        patch=dict(title="keep"),
    )
    assert client.patch(BASE + "/desk/state", json=request).is_success
    offline = module("store").read("desk")
    assert offline["state"]["active_gate"]["status"] == "approved"
    assert not offline["archived_at"]
    paused.rename(live)
    data = json.loads(live.read_text())
    data["slots"][0]["rounds"].append(dict(round=2, goal="new", stage="running"))
    data["slots"].append(
        dict(slotId="extra", rounds=[dict(goal="more", stage="running")])
    )
    data["state"]["revision"] += 1
    data["updatedAt"] += 10
    live.write_text(json.dumps(data))
    rollout(home, "member", native("user", "second"))
    assert sync_desktop(client) == ["desk"]
    current = module("store").read("desk")
    assert current["state"]["active_gate"]["status"] == "approved"
    assert current["title"] == "keep"
    assert [s["goal"] for s in current["slots"]] == ["new", "more"]
    assert not sync_desktop(client)
    with module("host").database() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM project_messages WHERE slot_id='web'"
            ).fetchone()[0]
            == 2
        )


def test_concurrent_desktop_state_and_local_edit_never_overwrite_source(client, live, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    sync_desktop(client)
    md = live.with_name("STATE.md")
    md.write_text("original summary")
    desktop = json.loads(live.read_text())
    desktop["state"].update(revision=13, title="new desktop state")
    store = module("store")
    save = store.save

    def desktop_update():
        live.write_text(json.dumps(desktop))
        md.write_text("new desktop summary")

    def concurrent_save(db, project):
        # Desktop is independent of the SQLite writer transaction.
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(desktop_update).result(timeout=2)
        save(db, project)

    url = BASE + "/desk/state"
    with monkeypatch.context() as patch:
        patch.setattr(store, "save", concurrent_save)
        assert client.patch(url, json=dict(expected_revision=12, patch=dict(title="local"))).is_success
    assert json.loads(live.read_text()) == desktop
    assert md.read_text() == "new desktop summary"
    assert store.read("desk")["title"] == "local"
    assert client.patch(url, json=dict(expected_revision=12, patch=dict(title="stale"))).status_code == 409
    assert store.read("desk")["title"] == "local"


def test_live_deleted_closed_squad_can_be_explicitly_reimported(client, live):
    data = json.loads(live.read_text())
    sync_desktop(client)
    data.update(status="closed", updatedAt=data["updatedAt"] + 10)
    data["state"]["revision"] += 1
    live.write_text(json.dumps(data))
    assert client.delete(BASE + "/desk").is_success
    assert not sync_desktop(client)
    result = client.post(IMPORT, json=dict(squad_ids=["desk"], include_archived_as_archived=True)).json()
    assert result["imported_count"] == 1 and result["items"][0]["archived_at"]
    with module("host").database() as db:
        assert db.execute("SELECT count(*) FROM project_tombstones").fetchone()[0] == 0


def test_evidence_aware_merge(client, repo):
    kinds = ["merge", "test", "manual", "e2e"]
    room = client.post(
        BASE,
        json=dict(
            title="proof",
            repo_path=str(repo),
            criteria=[
                dict(
                    id=k,
                    text=k,
                    verification_kind=k,
                    evidence="logs/unit" if k == "test" else None,
                )
                for k in kinds
            ],
        ),
    ).json()
    url = BASE + "/" + room["summary"]["id"]
    (slot,) = dispatch(
        client, url, dict(slot_id="impl", task="code", criteria_ids=kinds)
    )
    path = Path(slot["worktree_path"])
    (path / "feature").write_text("feature")
    sha = commit(path)
    rev = client.get(url).json()["state"]["revision"]
    merged = client.post(
        url + "/slots/impl/integrate",
        json=dict(expected_revision=rev, verify_criteria=["test"]),
    ).json()["project"]
    merged_item, test, manual, e2e = merged["state"]["criteria"]
    assert merged_item["verified_at"] and merged_item["evidence"] == sha
    assert test["verified_at"] and test["evidence"] == "logs/unit"
    assert not manual["verified_at"] and not e2e["verified_at"]
    assert merged["summary"]["criteria_progress"] == dict(total=4, verified=2)


def test_brief_length_guards(client, room):
    too_long = "文" * 1201
    for patch in [
        dict(contracts=[too_long]),
        dict(criteria=[dict(id="x", text="x", detail=too_long)]),
    ]:
        assert (
            client.patch(
                room + "/state", json=dict(expected_revision=1, patch=patch)
            ).status_code
            == 422
        )
    assert (
        client.post(
            room + "/slots",
            json=dict(expected_revision=1, slots=[dict(slot_id="a", task=too_long)]),
        ).status_code
        == 422
    )
    assert client.patch(
        room + "/state",
        json=dict(expected_revision=1, patch=dict(contracts=[too_long[1:]])),
    ).is_success


def test_brief_routing_and_clean_continuation(client, room, monkeypatch):
    from backend.agent import preferences
    from backend.runtime import codex_catalog

    preferences.save("写代码用 codex test-engine\n复杂分析用 claude test-reader")
    monkeypatch.setattr(
        codex_catalog,
        "resolve_effort",
        lambda provider, model, requested, **kw: (
            requested or kw["task_mode"] + "-effort"
        ),
    )
    assert client.patch(
        room + "/state",
        json=dict(
            expected_revision=1,
            patch=dict(
                intent="PRIVATE_INTENT",
                contracts=["PRIVATE_CONTRACT"],
                invariants=["PRIVATE_INVARIANT"],
            ),
        ),
    ).is_success
    impl, review = dispatch(
        client,
        room,
        dict(
            slot_id="dev", task="PRIVATE_TASK", inputs=["api.md"], criteria_ids=["c1"]
        ),
        dict(
            slot_id="blind",
            task="PRIVATE_STORY",
            goal="PRIVATE_GOAL",
            continuity="clean",
            inputs=["spec.md"],
            criteria_ids=["c2"],
            share_node_modules=False,
        ),
        revision=2,
    )
    tasks = {task["title"]: task for task in client.calls}
    dev = tasks["dev"]
    assert (dev["target_provider"], dev["target_model"], dev["target_effort"]) == (
        "codex",
        "test-engine",
        "execute-effort",
    )
    assert impl["share_node_modules"] and not review["share_node_modules"]
    assert all(
        v in dev["prompt"]
        for v in [
            "# Role Brief",
            "PRIVATE_TASK",
            "PRIVATE_INTENT",
            "PRIVATE_INVARIANT",
            "PRIVATE_CONTRACT",
            "api.md",
            "c1",
            review["worktree_path"],
            "node_modules",
            ".patch",
            "escalate",
        ]
    )
    assert (
        "c2"
        not in dev["prompt"].split("## Inputs")[0].split("## Acceptance Criteria")[1]
    )
    assert tasks["blind"]["target_model"] == "test-reader"
    assert client.post(
        room + "/slots/blind/steer",
        json=dict(text="PRIVATE_STEER", request_id=str(uuid4())),
    ).is_success
    wait_until(lambda: not module("runtime")._workers)
    for task in (tasks["blind"], client.calls[-1]):
        assert task["task_mode"] == "review"
        assert (
            "PRIVATE_" not in json.dumps(task)
            and "[Standing Squad]" not in task["prompt"]
        )
        assert all(
            v in task["prompt"]
            for v in ("spec.md", "c2", "blocking defects only", "recheck")
        )
    assert client.calls[-1]["native_session_id"] == "native-blind"


def test_incremental_brief_invalidated_by_state(client, room):
    dispatch(
        client, room, dict(slot_id="dev", task="x", workspace="shared", read_only=True)
    )

    def steer():
        client.post(
            room + "/slots/dev/steer",
            json=dict(request_id=str(uuid4()), text="continue"),
        )
        wait_until(lambda: not module("runtime")._workers)
        return client.calls[-1]["prompt"]

    assert "unchanged contract" in steer()
    rev = client.get(room).json()["state"]["revision"]
    assert client.patch(
        room + "/state",
        json=dict(expected_revision=rev, patch=dict(contracts=["updated contract"])),
    ).is_success
    assert "updated contract" in steer()


@pytest.mark.parametrize(
    ("status", "stage"), [("blocked", "blocked"), ("escalate", "escalated")]
)
def test_structured_receipt_attention(client, room, status, stage):
    async def execute(*args, **kwargs):
        return runners.RunnerResult(f"""status: {status}
summary: missing API
## Verification
- pytest 1 failed
## Unrequested Additions & Decisions
- keep endpoint
## Deliverables
- [report] check | ./review.md
""")

    client.port.executor = execute
    (slot,) = dispatch(
        client,
        room,
        dict(slot_id="audit", task="x", workspace="shared", continuity="clean"),
    )
    assert (slot["receipt_status"], slot["stage"], slot["activity"]) == (
        status,
        stage,
        "waiting",
    )
    assert slot["receipt_summary"] == "missing API"
    assert slot["verification"] == ["pytest 1 failed"]
    assert slot["assumptions"] == ["keep endpoint"]
    assert slot["deliverables"] == [
        dict(kind="report", label="check", target="./review.md")
    ]
    assert client.get(room).json()["summary"]["lifecycle"] == "exception"


def test_native_receipt(client):
    parse_receipt = module("briefs").parse_receipt

    receipt = parse_receipt(
        "<closeout>\nstatus: partial\nanswer: incomplete\nverified: pytest 3 passed\nartifacts: ./r.md\n</closeout>"
    )
    assert (
        receipt["receipt_summary"] == "incomplete"
        and receipt["receipt_status"] == "blocked"
    )
    assert receipt["verification"] == ["pytest 3 passed"]
    assert receipt["deliverables"][0]["label"] == "./r.md"


def test_quotes_migrate_and_enforce_scope(client, room, tmp_path):
    with sqlite3.connect(":memory:") as db:
        db.execute(
            "CREATE TABLE project_messages(id INTEGER PRIMARY KEY, project_id TEXT, slot_id TEXT)"
        )
        db.execute("INSERT INTO project_messages VALUES(4,'a','')")
        ensure_schema(db)
        ensure_schema(db)
        assert db.execute(
            "SELECT reply_to,quoted_text,quoted_role FROM project_messages WHERE id=4"
        ).fetchone() == (None, None, None)
    url = room + "/messages"
    client.post(url, json=dict(text="hello", request_id=str(uuid4())))
    wait_until(lambda: not module("runtime")._workers)
    original = client.get(url).json()["messages"][-1]
    body = dict(
        text="why",
        reply_to=original["id"],
        quoted_role="user",
        quoted_text=SECRET,
        request_id=str(uuid4()),
    )
    result = client.post(url, json=body).json()["message"]
    wait_until(lambda: not module("runtime")._workers)
    assert (result["quoted_text"], result["quoted_role"]) == (
        original["text"],
        "assistant",
    )
    assert original["text"] in client.calls[-1]["prompt"]
    assert client.post(url, json=body).json()["deduplicated"]
    assert client.get(url).json()["messages"][-2]["reply_to"] == original["id"]
    other = client.post(BASE, json=dict(title="other", repo_path=str(tmp_path))).json()[
        "summary"
    ]["id"]
    assert client.post(BASE + "/" + other + "/messages", json=body).status_code == 422


def test_thread_presence_only_for_project_anchor(client, room):
    def lookup(thread):
        return client.get(BASE + "/by-thread/" + thread).json()

    assert lookup("unknown") == dict(
        role="standalone", project_id=None, revision=None, directive=""
    )
    dispatch(
        client,
        room,
        dict(slot_id="slot", task="read", read_only=True, workspace="shared"),
    )
    assert lookup("native-slot")["role"] == "worker"
    assert lookup("native-slot")["directive"] == ""
    client.post(room + "/messages", json=dict(text="hello", request_id=str(uuid4())))
    wait_until(lambda: not module("runtime")._workers)
    result = lookup("native-项目")
    assert result["role"] == "anchor" and result["revision"] == 3
    assert result["directive"] in client.calls[-1]["prompt"]
    assert (
        "[Standing Squad] squadId=" in result["directive"]
        and "slot_id=slot" in result["directive"]
    )
    client.patch(room + "/state", json=dict(expected_revision=3, archive=True))
    archived = lookup("native-项目")
    assert (
        "Reset" in archived["directive"]
        and "[Standing Squad]" not in archived["directive"]
    )


def test_incremental_rollout_activities(client, codex_dirs, tmp_path):
    _, home = codex_dirs
    pid = client.post(
        BASE, json=dict(repo_path=str(tmp_path), title="x", anchor_thread_id="session")
    ).json()["summary"]["id"]
    url = BASE + "/" + pid + "/messages"
    rollout(
        home,
        "session",
        native("user", "question"),
        dict(
            type="response_item",
            payload=dict(
                type="function_call",
                call_id="cmd",
                name="exec_command",
                arguments=json.dumps(dict(cmd="pytest -q")),
            ),
        ),
    )
    assert not client.get(url).json()["messages"][0]["activities"]
    rollout(
        home,
        "session",
        dict(
            type="response_item",
            payload=dict(
                type="function_call_output",
                call_id="cmd",
                output="Process exited with code 1\n" + SECRET,
            ),
        ),
        dict(
            type="event_msg",
            payload=dict(
                type="exec_command_end",
                call_id="x",
                command=["git", "status"],
                exit_code=0,
            ),
        ),
        native("assistant", "reply"),
    )
    page = client.get(url).json()
    assert page == client.get(url).json() and SECRET not in str(page)
    a, b = page["messages"][-1]["activities"]
    assert a["title"] == "pytest -q" and not a["ok"] and not a["pending"]
    assert b["title"] == "git status" and b["ok"]


def test_controlled_project_tools_and_attention(client, room):
    from backend.agent import tool_schemas, tools

    names = {
        "list_projects",
        "watch_project",
        "inspect_project",
        "resolve_project_gate",
    }
    assert not names.intersection(
        item["function"]["name"] for item in tool_schemas.TOOLS
    )
    pid = room.split("/")[-1]

    def call(name, **args):
        if name != "list_projects":
            args.update(project_id=pid)
        ok, data, _, task = tools.execute_tool(
            f"plugin__{ID}__" + name, args, dict(id=17)
        )
        assert task is None and ok == data["ok"]
        return data

    def items():
        with storage.database() as db:
            return [
                dict(r)
                for r in db.execute("SELECT * FROM attention_items ORDER BY created_at")
            ]

    assert call("list_projects")["items"][0]["watch_level"] == "decisions"
    assert (
        call(
            "watch_project",
            watch_level="milestones",
            expected_revision=1,
            origin_message_id=17,
        )["summary"]["origin_message_id"]
        == 17
    )
    assert not call("watch_project", watch_level="off", expected_revision=1)["ok"]
    gate = dict(
        id="choose",
        title="ship?",
        kind="choice",
        question="go? " + SECRET,
        options=[dict(id="yes", label="Yes")],
    )
    assert client.patch(
        room + "/state", json=dict(expected_revision=2, patch=dict(active_gate=gate))
    ).is_success
    inspect = call("inspect_project")
    assert inspect["state"]["active_gate"]["id"] == "choose"
    with module("store").database(True) as db:
        module("store").save(db, module("store").load(db, pid))
    assert (
        len(items()) == 1
        and items()[0]["level"] == "decision"
        and SECRET not in str(items())
    )
    args = dict(
        expected_revision=3, status="approved", gate_id="choose", option_id="yes"
    )
    for bad in (
        dict(gate_id="missing"),
        dict(option_id="no"),
        dict(expected_revision=2),
        dict(expected_revision=True),
    ):
        assert not call("resolve_project_gate", **(args | bad))["ok"]
    assert (
        call("resolve_project_gate", **args)["state"]["active_gate"]["resolution_text"]
        == "Yes"
    )
    assert not call("resolve_project_gate", **args)["ok"]
    assert client.patch(
        room + "/state",
        json=dict(
            expected_revision=4,
            patch=dict(open_blockers=[dict(id="x", summary="missing")]),
        ),
    ).is_success
    assert client.patch(
        room + "/state",
        json=dict(
            expected_revision=5,
            patch=dict(open_blockers=[]),
            verify_criteria=["c1", "c2"],
        ),
    ).is_success
    assert call("watch_project", watch_level="off", expected_revision=6)["ok"]
    assert client.patch(
        room + "/state", json=dict(expected_revision=7, patch=dict(active_gate=gate))
    ).is_success
    assert [(row["level"], row["status"]) for row in items()] == [
        ("decision", "resolved"),
        ("followup", "resolved"),
    ]
    assert all(row["origin_message_id"] == 17 for row in items())


def test_project_notifications_rollback(client, room):
    pid = room.split("/")[-1]
    with pytest.raises(RuntimeError), module("store").database(True) as db:
        project = module("store").load(db, pid)
        project["state"]["open_blockers"] = [dict(id="x", summary="missing")]
        module("store").save(db, project)
        raise RuntimeError("rollback")
    with storage.database() as db:
        assert not db.execute("SELECT 1 FROM attention_items").fetchall()


def test_clean_live_steer_never_forwards_raw_inbox(client, room):
    received = []

    async def live(task, context, progress, cancel, *, control, **kwargs):
        received.append((task, context))
        await asyncio.wait_for(control.steer_event.wait(), timeout=5)
        await control.complete_turn(
            control.initial_message_id, "status: blocked", "done"
        )
        received.append((await control.pop_next()).content)
        return runners.RunnerResult("status: done")

    client.port.executor = live
    spec = dict(
        slot_id="blind",
        task="HIDDEN narrative",
        handle="HIDDEN handle",
        continuity="clean",
        task_mode="design",
        workspace="shared",
        inputs=["objective.md"],
    )
    assert client.post(
        room + "/slots", json=dict(expected_revision=1, slots=[spec])
    ).is_success
    wait_until(lambda: received)
    assert client.post(
        room + "/slots/blind/steer",
        json=dict(text="HIDDEN diagnosis", request_id=str(uuid4())),
    ).is_success
    wait_until(lambda: not module("runtime")._workers)
    assert "HIDDEN" not in str(received)
    assert "objective.md" in received[1] and "blocking defects only" in received[1]
    assert received[0][0]["task_mode"] == "design"


def test_external_state_keeps_watch_and_verification_policy(client, live):
    sync_desktop(client)
    models = module("models")

    module("store").watch(
        "desk",
        models.Watch(expected_revision=12, watch_level="off", origin_message_id=11),
    )
    state = module("store").read("desk")["state"]
    criteria = [
        dict(id=c["id"], text=c["text"], detail=c["detail"]) for c in state["criteria"]
    ]
    criteria[0].update(verification_kind="manual", evidence="manual notes")
    assert client.patch(
        BASE + "/desk/state",
        json=dict(expected_revision=13, patch=dict(criteria=criteria)),
    ).is_success
    data = json.loads(live.read_text())
    data["state"].update(revision=15, title="remote change")
    live.write_text(json.dumps(data))
    assert sync_desktop(client) == ["desk"]
    current = module("store").read("desk")
    assert current["watch_level"] == "off" and current["origin_message_id"] == 11
    first = current["state"]["criteria"][0]
    assert (
        first["verification_kind"] == "manual" and first["evidence"] == "manual notes"
    )
    data["state"]["criteria"][0]["verificationKind"] = "merge"
    data["state"]["revision"] += 1
    data["slots"][0]["rounds"][-1]["goal"] = "x" * 1300
    live.write_text(json.dumps(data))
    assert sync_desktop(client) == ["desk"]
    current = module("store").read("desk")
    first = current["state"]["criteria"][0]
    assert first["verification_kind"] == "merge" and first["evidence"] is None
    assert current["slots"][0]["goal"] == "x" * 1300


def test_bound_anchor_never_forks_and_main_turn_omits_closeout(client, tmp_path):
    from backend.runtime import runners

    prompt = runners.build_followup_prompt(
        {"title": "proj", "main": True},
        [{"role": "user", "content": "hi"}],
        "总结进度",
    )
    assert "<closeout>" not in prompt and "后台子任务" not in prompt
    assert prompt == "总结进度"

    pid = client.post(
        BASE,
        json=dict(
            repo_path=str(tmp_path),
            title="locked-anchor",
            anchor_thread_id="01a29630-6c8a-7190-bd7c-421d84639755",
        ),
    ).json()["summary"]["id"]
    module("runtime").save_thread(pid, "", "01a2986d-5f0b-7720-b292-1915add52393")
    assert (
        module("store").read(pid)["anchor_thread_id"]
        == "01a29630-6c8a-7190-bd7c-421d84639755"
    )


def test_desktop_anchor_bridge_routes_to_live_studio_without_forking(
    client, codex_dirs, repo
):
    import http.server
    import threading
    import time

    squads, home = codex_dirs
    squad_id = "e7774a97-8817-4548-ba57-3b890ed27300"
    anchor_id = "01a29630-6c8a-7190-bd7c-421d84639755"
    calls = []
    polls = [0]

    class StudioHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            polls[0] += 1
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if polls[0] == 1:
                body = {"threadId": anchor_id, "messageTurnIds": True, "status": "idle", "messages": [{"id": "m0", "role": "assistant", "text": "prev"}]}
            elif polls[0] == 2:
                body = {
                    "threadId": anchor_id,
                    "status": "running",
                    "messages": [
                        {"id": "m0", "role": "assistant", "text": "prev"},
                        {"id": "u1", "turnId": "t1", "role": "user", "text": calls[-1]["text"]},
                        {
                            "id": "a1",
                            "turnId": "t1",
                            "role": "assistant",
                            "phase": "final_answer",
                            "text": "桌面原会话",
                            "activities": [{"id": "c1", "type": "command", "command": "git status", "status": "done"}],
                        },
                    ],
                }
            else:
                body = {
                    "threadId": anchor_id,
                    "status": "idle",
                    "messages": [
                        {"id": "m0", "role": "assistant", "text": "prev"},
                        {"id": "u1", "turnId": "t1", "role": "user", "text": calls[-1]["text"]},
                        {
                            "id": "a1",
                            "turnId": "t1",
                            "role": "assistant",
                            "phase": "final_answer",
                            "text": "桌面原会话已直接回复。",
                            "activities": [{"id": "c1", "type": "command", "command": "git status", "status": "done"}],
                        },
                    ],
                }
            self.wfile.write(json.dumps(body).encode())

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            payload = json.loads(self.rfile.read(length).decode())
            calls.append({"header": self.headers.get("X-Neko-Bridge"), **payload})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"sent": True, "threadId": anchor_id, "turnId": "t1", "requestId": payload["requestId"]}).encode())

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StudioHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        write_squad(squads, repo, squad_id, anchor_id, slots=[])
        (squads / "studio.json").write_text(
            json.dumps({"port": server.server_address[1], "token": "tok-123"})
        )
        sessions = home / "sessions/2026/12/21"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / f"rollout-2026-12-21T00-00-00-{anchor_id}.jsonl").write_text("")
        imp = client.post(
            IMPORT, json={"squad_ids": [squad_id], "only_live": True}
        )
        assert imp.status_code == 200 and imp.json()["imported_count"] == 1
        sent = client.post(
            f"{BASE}/{squad_id}/messages",
            json={
                "text": "总结一下",
                "request_id": "11111111-1111-4111-8111-111111111111",
            },
        )
        assert sent.status_code == 200
        deadline = time.monotonic() + 5.0
        feed = {}
        while time.monotonic() < deadline:
            feed = client.get(f"{BASE}/{squad_id}/messages").json()
            if feed.get("run_state") == "idle" and len(feed.get("messages", [])) >= 2:
                break
            time.sleep(0.1)
        assert feed["thread_id"] == anchor_id
        assert feed["messages"][-1]["role"] == "assistant"
        assert feed["messages"][-1]["status"] == "done"
        assert feed["messages"][-1]["text"] == "桌面原会话已直接回复。"
        assert calls == [
            {
                "header": "desktop-anchor",
                "text": "总结一下",
                "requestId": "11111111-1111-4111-8111-111111111111",
            }
        ]
        assert not client.calls  # Local CLI runner was NEVER spawned!
    finally:
        server.shutdown()


def test_legacy_database_rejects_symlinked_directory(client, tmp_path, monkeypatch):
    from dataclasses import replace

    host = module("host")
    ctx = host.ctx
    (ctx.data_dir.parent / "dev-projects").symlink_to(tmp_path, target_is_directory=True)
    # No probing outside storage:own by default; opt-in must reject the link.
    monkeypatch.setattr(host, "ctx", ctx)
    host.initialize(ctx)
    with pytest.raises(ValueError, match="符号链接"):
        host.initialize(replace(ctx, config={**ctx.config, "import_legacy_database": True}))


def test_isolated_sqlite_never_touches_main_db_and_migrates_prev_plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    with storage.database() as db:
        db.execute("CREATE TABLE projects(id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO projects VALUES('host_owned')")
    prev_dir = tmp_path / "plugin_data/dev-projects"
    prev_dir.mkdir(parents=True)
    with sqlite3.connect(prev_dir / "projects.sqlite3") as db:
        db.executescript("""
            CREATE TABLE projects(id TEXT PRIMARY KEY,slug TEXT,document TEXT,updated_at TEXT);
            CREATE TABLE project_messages(id INTEGER PRIMARY KEY,project_id TEXT,slot_id TEXT,
                request_id TEXT,role TEXT,text TEXT,status TEXT,mode TEXT,created_at TEXT);
            CREATE TABLE project_tombstones(id TEXT PRIMARY KEY,source_revision INTEGER,deleted_at TEXT);
            INSERT INTO project_messages VALUES (23,'old','','request','assistant','history','done','queue','now');
            INSERT INTO project_tombstones VALUES('gone',7,'then');
        """)
        doc = dict(
            id="old",
            slug="old",
            title="older",
            run_state="idle",
            slots=[],
            archived_at=None,
            anchor_thread_id=None,
            anchor_provider="codex",
            state=dict(revision=3, criteria=[], open_blockers=[], active_gate=None),
        )
        db.execute("INSERT INTO projects VALUES('old','old',?,'now')", (json.dumps(doc),))

    @asynccontextmanager
    async def lifespan(app):
        service = manager.PluginManager(tmp_path, builtins=REPO / "plugins")
        await service.start()
        manager.set_host(service)
        try:
            yield
        finally:
            await service.close()
            manager.set_host(None)

    app = FastAPI(lifespan=lifespan)
    app.include_router(router)
    with TestClient(app) as api:
        assert api.patch(
            PLUGIN + "/config",
            json={"config": {"copilot_bridge_enabled": False, "codex_desktop_sync": False, "import_legacy_database": True}},
        ).is_success
        assert api.post(PLUGIN + "/enable").json()["status"] == "active"
        assert api.get(BASE + "/old/messages").json()["messages"][0]["id"] == 23
        with storage.database() as db:
            assert db.execute("SELECT id FROM projects").fetchone()[0] == "host_owned"
        with sqlite3.connect(tmp_path / f"plugin_data/{ID}/projects.sqlite3") as db:
            assert db.execute("SELECT id FROM project_tombstones").fetchone()[0] == "gone"


@pytest.mark.parametrize(
    "custom,mode,choice,status",
    [
        (False, "option", "approve", "approved"),
        (False, "option", "changes", "changes_requested"),
        (True, "option", "choice_0", "approved"),
        (True, "dismiss", "choice_0", "changes_requested"),
    ],
)
def test_decision_requires_current_card_option(
    client, room, custom, mode, choice, status
):
    gate = dict(
        id="g",
        kind="blueprint",
        title="选择",
        question="确认？",
        options=[dict(id="中文", label="通过")] if custom else [],
    )
    assert client.patch(
        room + "/state", json=dict(expected_revision=1, patch=dict(active_gate=gate))
    ).is_success
    plugin = manager.host().get(ID).instance

    def decide(option, action):
        return asyncio.run(
            plugin.resolve_attention_decision(
                "gate:" + room.split("/")[-1],
                option_id=option,
                mode=action,
                expected_revision=2,
                resolution_text="",
            )
        )

    for bad in (None, "", [], "approve" if custom else "Approve", "中文", " changes "):
        with pytest.raises(HTTPException) as exc:
            decide(bad, "option")
        assert (exc.value.status_code, exc.value.detail) == (409, "选项已失效")
        assert client.get(room).json()["state"]["active_gate"]["status"] == "open"
    resolved = decide(choice, mode)["state"]["active_gate"]
    assert resolved["status"] == status
    if mode != "option":
        assert resolved["resolution_text"] == "已关闭"


@pytest.mark.parametrize("code", [401, 403, 404])
def test_imported_anchor_preflight_denied_resumes_same_cli_session(client, live, monkeypatch, code):
    import httpx

    assert sync_desktop(client) == ["desk"]
    (live.parent.parent / "studio.json").write_text(json.dumps({"port": 1234, "token": "test"}))
    methods = []

    async def denied(request):
        methods.append(request.method)
        return httpx.Response(code)

    mock_outbound(monkeypatch, manager.host().get(ID).instance.ctx.http, denied)
    url = BASE + "/desk/messages"
    assert client.post(url, json={"text": "继续", "request_id": str(uuid4())}).is_success
    wait_until(lambda: not module("runtime")._workers)
    assert methods == ["GET"]  # A preflight failure is safe to retry; no desktop POST.
    task, = client.calls
    assert task["require_session"] and task["native_session_id"] == "desktop"
    assert client.get(url).json()["messages"][-1]["status"] == "done"


@pytest.mark.parametrize("code", [401, 403, 404])
def test_imported_anchor_post_failure_never_runs_cli(client, live, monkeypatch, code):
    import httpx

    assert sync_desktop(client) == ["desk"]
    (live.parent.parent / "studio.json").write_text(json.dumps({"port": 1234, "token": "test"}))
    methods = []

    async def send(request):
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=dict(threadId="desktop", messages=[], status="idle"))
        return httpx.Response(code)

    mock_outbound(monkeypatch, manager.host().get(ID).instance.ctx.http, send)
    url = BASE + "/desk/messages"
    assert client.post(url, json={"text": "继续", "request_id": str(uuid4())}).is_success
    wait_until(lambda: not module("runtime")._workers)
    assert methods == ["GET", "POST"] and not client.calls
    assert client.get(url).json()["messages"][-1]["status"] == "failed"


@pytest.mark.parametrize(
    "outcome,error,polls",
    [
        ("idle", "未返回文本", 3),
        ("legacy-idle", "未返回文本", 3),
        ("waitingOnApproval", "审批", 1),
        ("waitingOnUserInput", "交互确认", 1),
        ("interrupted", "异常结束", 1),
        ("invalid-feed", "格式无效", 1),
        ("network-error", "PluginHttpError", 1),
        ("hung", "超时", 1),
        ("cancel", "已停止等待", 1),
    ],
)
def test_anchor_bridge_polling_has_bounded_terminal_results(client, monkeypatch, outcome, error, polls):
    import httpx

    bridge = module("desktop_bridge")
    monkeypatch.setattr(bridge, "studio_endpoint", lambda _: ("http://127.0.0.1", SECRET))
    monkeypatch.setattr(config, "SUBTASK_TIMEOUT", 0)
    monkeypatch.setattr(bridge, "_DEFAULT_BRIDGE_TIMEOUT_SEC", 0.2)
    monkeypatch.setattr(bridge, "_POLL_INTERVAL_SEC", 0)
    row = dict(reply_to=None, text="消息", request_id="id")
    calls = []

    async def run():
        cancel_event = asyncio.Event()
        poll_closed = asyncio.Event()
        strict = outcome != "legacy-idle"

        async def send(request):
            calls.append(request.method)
            if len(calls) == 1:
                return httpx.Response(200, json=dict(threadId="thread", messages=[], messageTurnIds=strict))
            if request.method == "POST":
                return httpx.Response(200, json=dict(sent=True, threadId="thread", requestId="id", turnId="turn"))
            if outcome == "invalid-feed":
                return httpx.Response(200, json=["invalid"])
            if outcome == "network-error":
                raise httpx.ReadError(SECRET)
            if outcome in {"hung", "cancel"}:
                if outcome == "cancel":
                    cancel_event.set()
                try:
                    await asyncio.Future()
                finally:
                    poll_closed.set()
            msg = dict(id="user", role="user")
            if strict:
                msg["turnId"] = "turn"
            return httpx.Response(200, json=dict(
                threadId="thread", messages=[msg], status="idle" if outcome == "legacy-idle" else outcome,
            ))

        mock_outbound(monkeypatch, manager.host().get(ID).instance.ctx.http, send)
        result = await asyncio.wait_for(bridge.send_anchor_turn(
            dict(id="p", anchor_thread_id="thread"), row, cancel_event, None, None,
        ), timeout=2)
        assert error in result.error and SECRET not in result.error
        if outcome in {"hung", "cancel"}:
            assert poll_closed.is_set()

    asyncio.run(run())
    assert calls == ["GET", "POST", *(["GET"] * polls)]


def test_anchor_auth_fallback_and_http_redaction(client, monkeypatch):
    import httpx

    bridge = module("desktop_bridge")
    monkeypatch.setattr(
        bridge, "studio_endpoint", lambda _: ("http://127.0.0.1", SECRET)
    )
    row = dict(reply_to=None, text="消息", request_id="id")
    calls = []

    async def send(request):
        assert request.headers["Authorization"] == "Bearer " + SECRET
        calls.append(request.method)
        code = codes.pop(0)
        return httpx.Response(
            code, json={"messages": [], "messageTurnIds": True, "sent": True, "threadId": "thread", "requestId": "id", "turnId": "turn", "error": SECRET}
        )

    mock_outbound(monkeypatch, manager.host().get(ID).instance.ctx.http, send)
    for codes in ([401], [403], [404], [502], [200, 401], [200, 302], [200, 200, 500]):
        calls.clear()
        status = codes[-1]
        fallback = codes in ([401], [403], [404])
        result = asyncio.run(
            bridge.send_anchor_turn(dict(id="p", anchor_thread_id="thread"), row, asyncio.Event(), None, None)
        )
        assert not codes
        if fallback:
            assert calls == ["GET"] and result is None
            continue
        assert str(status) in result.error and SECRET not in result.error


def test_anchor_rejects_wrong_thread_and_receipt(client, monkeypatch):
    import httpx

    bridge = module("desktop_bridge")
    monkeypatch.setattr(bridge, "studio_endpoint", lambda _: ("http://127.0.0.1", SECRET))
    row = dict(reply_to=None, text="消息", request_id="id")
    responses = []
    calls = []

    async def send(request):
        calls.append(request.method)
        return httpx.Response(200, json=responses.pop(0))

    mock_outbound(monkeypatch, manager.host().get(ID).instance.ctx.http, send)
    project = dict(id="p", anchor_thread_id="expected")
    responses.append(dict(threadId="other", messages=[]))
    result = asyncio.run(bridge.send_anchor_turn(project, row, asyncio.Event(), None, None))
    assert calls == ["GET"] and "未发送" in result.error
    calls.clear()
    responses.extend([dict(threadId="expected", messageTurnIds=True, messages=[]),
                      dict(sent=True, threadId="expected", requestId="other", turnId="turn")])
    result = asyncio.run(bridge.send_anchor_turn(project, row, asyncio.Event(), None, None))
    assert calls == ["GET", "POST"] and "状态未知" in result.error


def test_sidebar_keeps_human_and_anchor_threads(client, live):
    assert client.get(BASE + "/desktop-sidebar").json()["projects"] == []
    assert client.get(BASE + "/desktop-sidebar?sync=true").json()["hidden_thread_ids"] == ["member"]
    store = module("store")
    with store.database(True) as db:
        p = store.load(db, "desk")
        worker = p["slots"][0]
        p["slots"].extend(
            [
                dict(worker, slot_id="main", thread_id=p["anchor_thread_id"]),
                dict(
                    worker, slot_id="wait", thread_id="needs-input", activity="waiting"
                ),
                dict(worker, slot_id="fail", thread_id="error", activity="failed"),
                dict(worker, slot_id="pin", thread_id="visible", sidebar_hidden=False),
                dict(worker, slot_id="dup", thread_id="error"),
            ]
        )
        store.save(db, p)
    assert client.get(BASE + "/desktop-sidebar").json()["hidden_thread_ids"] == [
        "member"
    ]


def test_desktop_turns_resume_and_redact(client, repo, monkeypatch):
    monkeypatch.setattr(
        runners, "available_routes", lambda: {"claude": ["test"], "codex": ["native"]}
    )
    monkeypatch.setattr(
        codex_catalog, "cli_effort_levels", lambda _: ("high",)
    )
    model = "neko/claude/test"
    assert client.get(BASE + "/desktop-models").json()["models"] == [
        dict(id=model, efforts=["high"])
    ]
    threads = BASE + "/desktop-threads"
    assert (
        client.post(threads, json=dict(model="neko/claude/unknown")).status_code == 409
    )
    thread = client.post(threads, json=dict(model=model, cwd=str(repo))).json()
    body = dict(thread_id=thread["id"], text="问题", effort="high")
    turns = BASE + "/desktop-turns"
    assert client.post(turns, json={**body, "effort": "bad"}).status_code == 409
    for i in range(2):
        response = client.post(turns, json=body)
        assert response.is_success and SECRET not in response.text
        start, first, last, end = [json.loads(line) for line in response.iter_lines()]
        assert first["delta"] == "开始\n" and last["delta"]
        assert end["status"] == "completed"
        assert client.calls[i]["target_model"] == "test"
        assert client.calls[i]["require_session"] is bool(i)
        saved = client.get(threads + "/" + thread["id"])
        assert SECRET not in saved.text and "native-Desktop" not in saved.text
        assert saved.json()["turns"][i]["id"] == start["turn_id"]
    assert client.calls[1]["native_session_id"] == "native-Desktop"
    assert client.get(threads).json()["threads"][0]["preview"] == "问题"

    async def fail(*args, **kwargs):
        raise RuntimeError(SECRET)

    client.port.executor = fail
    response = client.post(turns, json=body)
    assert SECRET not in response.text
    assert json.loads(list(response.iter_lines())[-1])["status"] == "failed"


def test_exception_badge_and_legacy_inbox_cleanup(client, room):
    store = module("store")
    project = store.read(room.split("/")[-1])
    package = manager.host().get(ID)
    state = project["state"]
    key = "blocked:" + project["id"]
    with storage.database() as db:
        db.execute(
            """INSERT INTO attention_items
            (plugin_id,item_key,revision,level,title,created_at,updated_at)
            VALUES(?,?,?,'followup','legacy','now','now')""",
            (ID, key, state["revision"]),
        )
    state["open_blockers"] = [dict(summary="waiting for SDK")]
    store.project_attention(project)
    store.update_badge([project])
    assert store.summary(project)["lifecycle"] == "exception"
    assert package.badge["badge_count"] == 0
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT status FROM attention_items WHERE item_key=?", (key,)
            ).fetchone()[0]
            == "resolved"
        )
    state["active_gate"] = dict(status="open", title="ship?")
    assert store.summary(project)["lifecycle"] == "needs_you"
    store.update_badge([project])
    assert package.badge["badge_count"] == 1
    project["watch_level"] = "off"
    store.update_badge([project])
    assert package.badge["badge_count"] == 0
    state.update(active_gate=None, open_blockers=[])
    project["slots"] = [
        dict(
            slot_id="test",
            handle="test",
            stage="waiting",
            activity="waiting",
            outside_touches=[],
            forbid_violations=[],
        )
    ]
    assert store.summary(project)["lifecycle"] == "idle"


def test_native_thread_discovery_and_import_with_optional_external_squads(
    client, repo, monkeypatch, tmp_path
):
    import sqlite3
    import time

    home = tmp_path / "home"
    codex = home / ".codex"
    codex.mkdir(parents=True)
    external_squads = home / "external/squads-v2"
    external_squads.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.delenv("NEKO_CODEX_SQUADS_DIR", raising=False)

    write_squad(external_squads, repo, "sq-1", "thread-sq-1")
    rollout(codex, "thread-sq-1", native("user", "squad hello"))

    notes_dir = tmp_path / "notes"
    notes_dir.mkdir()
    now_ts = int(time.time())
    db = sqlite3.connect(codex / "state_5.sqlite")
    db.executescript(
        """
        CREATE TABLE thread_sections (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            cwd TEXT NOT NULL,
            title TEXT NOT NULL,
            name TEXT,
            preview TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL,
            archived INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            recency_at INTEGER NOT NULL DEFAULT 0,
            thread_section_id TEXT,
            is_pinned INTEGER NOT NULL DEFAULT 0,
            attached_thread_parent_id TEXT
        );
        """
    )
    db.execute("INSERT INTO thread_sections VALUES ('sec-1', 'AI学习')")
    rows = [
        ("thread-sq-1", str(repo), "squad anchor", "小队主聊", "hi", "vscode", 0, now_ts, now_ts, now_ts, None, 0, None),
        ("thread-native-1", str(notes_dir), "原生讨论标题", "学习笔记", "hello", "vscode", 0, now_ts, now_ts, now_ts, "sec-1", 0, None),
        ("thread-pinned-1", str(repo), "置顶会话", None, "pinned", "vscode", 0, now_ts - 86400 * 30, now_ts - 86400 * 30, now_ts - 86400 * 30, None, 0, None),
        ("thread-role-noise", str(repo), "# Role Brief: review", "[@review] x", "brief", "vscode", 0, now_ts, now_ts, now_ts, None, 0, None),
        ("thread-subagent", str(repo), "sub", None, "sub", '{"subagent":{"other":"guardian"}}', 0, now_ts, now_ts, now_ts, None, 0, None),
    ]
    db.executemany(
        "INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows
    )
    db.commit()
    db.close()

    gstate = sqlite3.connect(codex / ".codex-global-state.sqlite")
    gstate.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    gstate.execute(
        "INSERT INTO settings VALUES ('app-server-pinned-thread-order-v1', ?)",
        (json.dumps(["thread-pinned-1"]),),
    )
    gstate.commit()
    gstate.close()

    rollout(codex, "thread-native-1", native("user", "native message"))

    resp = client.get(BASE + "/codex-candidates")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["source_dir"] is None
    assert payload["items"] == []
    thread_map = {t["anchor_thread_id"]: t for t in payload["threads"]}
    assert set(thread_map) == {"thread-sq-1", "thread-native-1", "thread-pinned-1"}
    assert thread_map["thread-pinned-1"]["pinned"] is True
    assert thread_map["thread-native-1"]["section_name"] == "AI学习"
    assert thread_map["thread-native-1"]["already_imported"] is False

    monkeypatch.setenv("NEKO_CODEX_SQUADS_DIR", str(external_squads))
    configured = client.get(BASE + "/codex-candidates").json()
    assert configured["source_dir"] == str(external_squads.resolve())
    assert [item["squad_id"] for item in configured["items"]] == ["sq-1"]
    assert "thread-sq-1" not in {t["anchor_thread_id"] for t in configured["threads"]}

    imported = client.post(IMPORT, json=dict(thread_ids=["thread-native-1"]))
    assert imported.status_code == 200
    data = imported.json()
    assert data["imported_count"] == 1
    assert data["project_ids"] == ["thread-native-1"]
    assert data["items"][0]["repo_path"] == str(notes_dir.resolve())
    assert data["items"][0]["criteria_progress"] == dict(verified=0, total=0)
    assert (
        client.get(BASE + "/thread-native-1/messages").json()["messages"][0]["text"]
        == "native message"
    )
    # Re-importing the same native thread is idempotent and marks it already_imported.
    again = client.post(IMPORT, json=dict(thread_ids=["thread-native-1"])).json()
    assert again["imported_count"] == 0 and again["updated_count"] == 1
    refreshed = client.get(BASE + "/codex-candidates").json()
    by_id = {t["anchor_thread_id"]: t for t in refreshed["threads"]}
    assert by_id["thread-native-1"]["already_imported"] is True
