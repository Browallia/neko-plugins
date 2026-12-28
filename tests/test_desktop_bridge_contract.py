"""Unit checks for the bridge wire contract, without loading a plugin package."""

import asyncio
import importlib
from types import SimpleNamespace

import pytest
from conftest import DEV_PROJECTS, REPO

from backend.plugins.sdk import RuntimeExecutionPort
from neko_plugin_sdk import RunnerResult


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO))
    bridge = importlib.import_module(f"plugins.{DEV_PROJECTS}.projects.desktop_bridge")
    ctx = SimpleNamespace(
        http=None,
        runtime=SimpleNamespace(subtask_timeout=0),
    )
    monkeypatch.setattr(bridge, "host", SimpleNamespace(ctx=ctx))
    return bridge


@pytest.mark.parametrize(
    ("result", "status"),
    [
        (RunnerResult("received", meta={"thread_id": "native"}), "done"),
        (RunnerResult("wrong session", meta={"thread_id": "another"}), "failed"),
        (RunnerResult(None, error="resume denied"), "failed"),
    ],
)
def test_native_thread_turn_requires_original_session_without_http(
    bridge, tmp_path, result, status
):
    calls = []

    async def run(task, history, progress, cancel, *, on_session, **kwargs):
        calls.append(task)
        assert task["main"] and task["task_mode"] == "review"
        assert task["native_session_id"] == "native" and task["require_session"]
        assert task["target_provider"] == "codex" and task["workdir"] == str(tmp_path)
        assert history[0]["content"].endswith("review") and "外部" in history[0]["content"]
        await on_session("native")
        return result

    bridge.host.ctx.runtime = RuntimeExecutionPort(executor=run)
    bridge.host.ctx.http = None
    outcome = asyncio.run(bridge.send_thread_turn("native", "review", str(tmp_path)))
    assert outcome == status
    assert len(calls) == 1
