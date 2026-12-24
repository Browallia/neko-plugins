"""Unit tests of project streaming, snapshot reads and filesystem scans."""

import asyncio
import importlib
import os
import subprocess
from threading import Barrier

import pytest
from conftest import DEV_PROJECTS, REPO

from backend.plugins.sdk import PluginContext
from backend.safety.secret_detector import redact_secrets


@pytest.fixture
def projects(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO))
    return importlib.import_module(f"plugins.{DEV_PROJECTS}.projects.api")


def conversation(projects):
    events = []
    turn = projects.runtime.Conversation("p", "", None)
    turn.active = True
    turn.sent = turn.buffer = ""
    turn.seq = 0
    turn.activities = []
    turn.emit = lambda kind, **payload: events.append((kind, payload))
    return turn, events


def test_deltas_before_newline_and_live_tool_updates(projects):
    async def run():
        turn, events = conversation(projects)
        await turn.delta("1234567")
        assert not events
        await turn.delta("8")
        assert turn.sent == "12345678"
        await turn.delta("好了。")
        assert turn.sent == "12345678好了。"
        await turn.delta("下一行\n")
        assert turn.sent.endswith("下一行\n")
        secret = "sk-1234abcdefGH567890XYZ"
        step = dict(id="read", kind="tool", title="检查 " + secret, status="running")
        await turn.step(step)
        await turn.step(dict(step, status="done"))
        assert events[-2][1]["activities"][0]["pending"]
        assert not events[-1][1]["activities"][0]["pending"]
        assert [e["seq"] for _, e in events] == [1, 2, 3, 4, 5]
        await turn.delta("开始\n" + secret[:9])
        await turn.delta(secret[9:])
        assert events[-1][1]["delta"] == "开始\n"
        assert turn.buffer == secret
        assert secret not in str(events)

    asyncio.run(run())


@pytest.mark.parametrize(
    "credential",
    [
        "sk-1234abcdefGH567890XYZ",
        "Authorization: Bearer Abcde1234567890XYZ",
        "Bearer Abcde1234567890XYZ",
        "github_pat_" + "Abc9" * 8,
        'api_key="Abcde1234567890XYZ"',
        "service_token=Abcde1234567890XYZ",
        "password: Abcde1234567890XYZ",
        "密码：Abcde1234567890XYZ",
        "https://user:pass123ABC@example.org",
        "postgres://user:pass123ABC@example.org/db",
        "验证码：123456",
        "verification_code=123456",
        "--my-token Abcde1234567890XYZ",
        'token="Abcde1234567890XYZ:1abc"',
        "-----BEGIN PRIVATE KEY-----\nprivate contents\n-----END PRIVATE KEY-----",
    ],
)
def test_split_credentials_never_reach_stream(projects, credential):
    text = "可以立即显示的内容，" + credential + "\n下一句。"
    expected = redact_secrets(text)
    assert "[已脱敏]" in expected

    async def check(chunks):
        turn, events = conversation(projects)
        for chunk in chunks:
            await turn.delta(chunk)
            assert expected.startswith(turn.sent)
        assert turn.sent.startswith("可以立即显示的内容，")
        assert (
            "".join(e["delta"] for _, e in events) + redact_secrets(turn.buffer)
            == expected
        )

    async def run():
        await check(text)
        for index in range(len(text)):
            await check((text[:index], text[index:]))

    asyncio.run(run())


def test_snapshot_skips_git_and_default_refresh_scans_in_parallel(
    projects, tmp_path, monkeypatch
):
    ctx = PluginContext(DEV_PROJECTS, {}, {}, None, data_dir=tmp_path)
    monkeypatch.setattr(projects.host, "ctx", ctx, raising=False)
    projects.host.initialize(ctx)
    slots = [
        dict(
            slot_id=str(i),
            handle=str(i),
            stage="quiescent",
            activity="quiescent",
            workspace="worktree",
            read_only=False,
            outside_touches=[],
            forbid_violations=[],
        )
        for i in range(4)
    ]
    with projects.store.database(True) as db:
        projects.store.save(
            db,
            dict(
                id="p",
                slug="p",
                run_state="idle",
                archived_at=None,
                slots=slots,
                state=dict(revision=1, active_gate=None, open_blockers=[], criteria=[]),
            ),
        )
    barrier = Barrier(4, timeout=5)
    scans = []

    def scan(project, slot):
        scans.append(slot["slot_id"])
        barrier.wait()
        return {}

    monkeypatch.setattr(projects.store, "workspace_state", scan)
    snapshot = projects.detail("p", refresh=False)
    assert not scans
    assert projects.detail("p") == snapshot
    assert sorted(scans) == ["0", "1", "2", "3"]


def test_worktree_registration_and_clean_diff(projects, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    path = tmp_path / "worker"
    repo.mkdir()
    git = projects.git_workspace
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    git.git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "--no-gpg-sign",
        "--allow-empty",
        "-qm",
        "base",
    )
    git.git(repo, "worktree", "add", "-b", "worker", str(path))
    slot = dict(
        workspace="worktree",
        worktree_path=str(path),
        _external=True,
        branch="worker",
        _base=git.head(repo, "main"),
        touches=[],
        forbid=[],
    )
    project = dict(repo_path=str(repo))
    commands = []
    original = git.git

    def record(repo, *args, **kwargs):
        commands.append(args)
        return original(repo, *args, **kwargs)

    monkeypatch.setattr(git, "git", record)
    monkeypatch.setattr(git, "monotonic", lambda: 10)
    git.registered(repo)
    _, info = git.snapshot(project, slot)
    assert info["changed_files"] == []
    assert not any(args[0] == "diff" for args in commands)
    assert sum(args[:2] == ("worktree", "list") for args in commands) == 1
    (path / "new").write_text("dirty")
    assert git.snapshot(project, slot)[1]["dirty_count"] == 1
    assert any(args[0] == "diff" for args in commands)
    git.git(repo, "worktree", "add", "-b", "other", str(tmp_path / "other"))
    assert (str(tmp_path / "other"), "refs/heads/other") in git.registered(repo)
    assert sum(args[:2] == ("worktree", "list") for args in commands) == 2
    git.git(path, "switch", "-c", "renamed")
    monkeypatch.setattr(git, "monotonic", lambda: 11)
    assert (str(path), "refs/heads/renamed") in git.registered(repo)


def test_rollout_cache_retries_only_missing_threads(projects, tmp_path, monkeypatch):
    sync = projects.codex_sync
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    first = sessions / "rollout-date-first.jsonl"
    second = sessions / "rollout-date-second.jsonl"
    threads = {"first", "second"}
    scans = []
    find = sync._find_rollouts

    def record(home, missing, active_only):
        scans.append(set(missing))
        return find(home, missing, active_only)

    monkeypatch.setattr(sync, "_find_rollouts", record)
    monkeypatch.setattr(sync, "monotonic", lambda: 10)
    assert sync.rollout_files(tmp_path, threads) == {}
    first.touch()
    assert sync.rollout_files(tmp_path, threads) == {"first": first}
    second.touch()
    assert sync.rollout_files(tmp_path, threads) == {"first": first, "second": second}
    assert sync.rollout_files(tmp_path, {"second"}) == {"second": second}
    assert scans == [threads, threads, {"second"}]


def test_rollout_cache_expiry_and_archive_rotation(projects, tmp_path, monkeypatch):
    sync = projects.codex_sync
    active = tmp_path / "sessions/rollout-date-thread-id.jsonl"
    archive = tmp_path / "archived_sessions" / active.name
    active.parent.mkdir()
    archive.parent.mkdir()
    active.touch()
    scans = []
    clock = [10]
    walk = os.walk

    def count(root):
        scans.append(root)
        return walk(root)

    monkeypatch.setattr(sync.os, "walk", count)
    monkeypatch.setattr(sync, "monotonic", lambda: clock[0])

    def lookup():
        return sync.rollout_files(tmp_path, {"thread-id"})

    assert lookup() == {"thread-id": active}
    clock[0] += 2.99
    assert lookup() == {"thread-id": active}
    assert len(scans) == 1
    clock[0] = 13
    assert lookup() == {"thread-id": active}
    assert len(scans) == 2
    active.rename(archive)
    assert lookup() == {"thread-id": archive}
    assert not sync.rollout_files(tmp_path, {"thread-id"}, active_only=True)
