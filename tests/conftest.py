import asyncio
import base64
import importlib.util
import json
import os
import sys
from pathlib import Path

import httpx
import pytest

HOST = Path(os.environ.get("PA_HOST", ".")).resolve()
if not (HOST / "neko_plugin_sdk/__init__.py").is_file():
    raise pytest.UsageError("请用 PA_HOST 指向 Neko v1.8.1 checkout")
sys.path.insert(0, str(HOST))

from backend.core import config, storage  # noqa: E402
from backend.plugins.manager import PluginManager  # noqa: E402
from backend.safety.broker import get_approval_broker  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
APPLE = "neko-plugin-apple-health"
BARK = "neko-plugin-bark"
CUSTOM_THEME = "neko-plugin-custom-theme"
DEV_PROJECTS = "neko-plugin-dev-projects"
TUNNEL = "neko-plugin-tunnel"
STRONG = "Sk9+aV8k1p%3TMvM_!e2jdKpD3XvL5"
TUNNEL_TOKEN = base64.b64encode(
    json.dumps(
        {
            "a": "test-account",
            "s": "c2VjcmV0",
            "t": "1d55ad14-a5d3-42df-bda2-dec60277e895",
        }
    ).encode()
).decode()


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("PORT", "18080")
    storage.init()
    return tmp_path


@pytest.fixture(scope="session")
def source_registry(tmp_path_factory):
    spec = importlib.util.spec_from_file_location(
        "build_registry", REPO / "scripts/build_registry.py"
    )
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    builder.ROOT = tmp_path_factory.mktemp("plugin-registry")
    builder.DIST = builder.ROOT / "dist"
    builder.build()
    return builder.ROOT / "registry.json"


async def new_host(root, token=STRONG, *, runtime_executor=None):
    host = PluginManager(root, builtins=root / "empty-builtin", token=token, runtime_executor=runtime_executor)
    await host.start()
    return host


async def enable(host, plugin_id, kind="local"):
    location = REPO / "plugins" / plugin_id if kind == "local" else REPO / "registry.json"
    state = await host.external(kind, str(location), plugin_id)
    assert state["requires_trust"]
    state = await host.enable(plugin_id, True, state["fingerprint"], confirm=True)
    assert state["enabled"] and host.get(plugin_id).instance
    return host.get(plugin_id).instance


async def wait_for_approval(tool, session):
    async with asyncio.timeout(5):
        while True:
            with storage.database() as db:
                row = db.execute(
                    """SELECT id,risk_level FROM approvals
                       WHERE status='pending' AND tool_name=? AND session_key=?""",
                    (tool, session),
                ).fetchone()
            if row:
                return row
            await asyncio.sleep(0.02)


async def approve_project_tool(turn, name, args, call_id, *, scope="once"):
    """Play the human approver, keeping the host's policy and token checks intact."""
    task = asyncio.create_task(turn.invoke(name, args, call_id))
    try:
        approval = await wait_for_approval(f"plugin__{DEV_PROJECTS}__{name}", f"lead:{turn.owner}")
        assert approval["risk_level"] == "L1"
        await asyncio.to_thread(get_approval_broker().resolve, approval["id"], scope)
        return await asyncio.wait_for(task, timeout=25)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def mock_outbound(monkeypatch, http, handler, *, dns=None):
    """Inject a transport, leaving the host's URL, DNS and tier checks active."""
    monkeypatch.setattr(http, "_transport", httpx.MockTransport(handler))
    if dns is not None:

        async def lookup(self, host, port, **kwargs):
            return [(0, 0, 0, "", (address, port)) for address in dns[host]]

        # The synchronous bridge runs on a separate worker loop.
        monkeypatch.setattr(type(asyncio.get_running_loop()), "getaddrinfo", lookup)

@pytest.fixture
def legacy_owner(monkeypatch):
    """Simulate a host without live_session for clients using bind_session_input."""
    from neko_plugin_sdk import RuntimeExecutionPort

    monkeypatch.setattr(RuntimeExecutionPort, "supports_live_input", False, raising=False)
