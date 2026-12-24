import asyncio
import importlib
import json
import os
import plistlib
import socket
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI

from backend.agent import preferences
from backend.api.plugins import router
from backend.core import config, storage
from backend.plugins import manager
from backend.plugins.manager import PluginManager
from backend.plugins.manifest import load_manifest
from backend.runtime import codex_catalog
from backend.runtime.adapters.codex import CodexAppServerAdapter

REPO = Path(__file__).resolve().parents[1]
ID = "neko-plugin-dev-projects"
PACKAGE = REPO / "plugins" / ID
MODEL = "copilot/gemini-pro"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PERSONAL_AGENT_CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("NEKO_CODEX_SQUADS_DIR", str(tmp_path / "squads"))
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": MODEL,
                        "visibility": "list",
                        "supported_reasoning_levels": [{"effort": "high"}],
                    },
                    {"slug": "hidden", "visibility": "hide"},
                ]
            }
        )
    )
    return tmp_path


def test_routing(home):
    (home / "config.toml").write_text("""
[runtimes.codex.provider]
name = "codex-copilot"
base_url = "http://127.0.0.1:22690"
model_catalog_json = "models.json"
http_headers = {"X-Codex-Copilot-Surface" = "codex"}
""")
    (home / "models_cache.json").write_text(
        '{"models":[{"slug":"native","visibility":"list"}]}'
    )
    assert codex_catalog.visible() == {"native": (), MODEL: ("high",)}
    assert codex_catalog.resolve_effort("codex", MODEL, "xhigh") == "high"
    assert preferences.parse(
        "主模型用 codex copilot/gemini-pro，写代码用 codex gemini-pro"
    ) == {"main": ("codex", MODEL), "code": ("codex", "gemini-pro")}
    command = CodexAppServerAdapter()._command
    argv = command(model=MODEL)
    prefix = "model_providers.codex-copilot."
    assert set(argv) >= {
        'model_provider="codex-copilot"',
        prefix + 'base_url="http://127.0.0.1:22690"',
        prefix + 'wire_api="responses"',
        prefix + "requires_openai_auth=false",
        prefix + 'http_headers.X-Codex-Copilot-Surface="codex"',
        f'model_catalog_json="{home / "models.json"}"',
    }
    assert command(model="native") == command()
    raw_toml = (home / "config.toml").read_text()
    (home / "config.toml").write_text(f'model = "{MODEL}"\n' + raw_toml)
    assert set(command(model="default")) >= {
        'model_provider="codex-copilot"',
        prefix + 'base_url="http://127.0.0.1:22690"',
    }
    (home / "config.toml").write_text(raw_toml)
    (home / "models.json").write_text("invalid")
    assert command(model=MODEL) == command()
    assert codex_catalog.visible() == {"native": ()}


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "http://localhost.example.org",
        "https://u:key@example.org",
        "https://host/?key=secret",
        "https://host/sk-1234abcdefGH567890XYZ",
        "http://127.0.0.1:bad",
    ],
)
def test_invalid_provider(url):
    assert not config.validate_codex_provider(
        dict(name="bridge", base_url=url, model_catalog_json="models.json")
    )


def test_permissions(home):
    path = home / "runtime/codex_provider.json"
    path.parent.mkdir()
    source = home / "provider"
    provider = dict(
        name="bridge",
        base_url="https://example.org/v1",
        model_catalog_json="models.json",
        host_pid=os.getpid(),
    )
    source.write_text(json.dumps(provider))
    source.chmod(0o600)
    path.symlink_to(source)
    assert not config.codex_provider()
    path.unlink()
    source.rename(path)
    path.chmod(0o644)
    assert not config.codex_provider()
    path.chmod(0o600)
    assert codex_catalog.provider_for(MODEL)
    provider["http_headers"] = {"Authorization": "Bearer secret"}
    path.write_text(json.dumps(provider))
    assert not config.codex_provider()
    assert "secret" not in str(CodexAppServerAdapter()._command(model=MODEL))


@pytest.fixture
def gateway(home):
    storage.init()

    @asynccontextmanager
    async def lifespan(app):
        service = PluginManager(home, builtins=REPO / "plugins")
        await service.start()
        manager.set_host(service)
        try:
            yield
        finally:
            await service.close()
            manager.set_host(None)

    app = FastAPI(lifespan=lifespan)
    app.include_router(router)

    @app.get("/health")
    def health():
        return {"bridge": "codex-copilot", "status": "ok"}

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(5)


def test_lifecycle(home, gateway, monkeypatch):
    monkeypatch.setattr(config, "AGY_BIN", "")
    monkeypatch.setattr(config, "CLAUDE_BIN", "")
    assert load_manifest(PACKAGE)["name"] == "研发项目与桌面伴侣"
    app = home / "ChatGPT.app"
    (app / "Contents").mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(
        plistlib.dumps({"CFBundleShortVersionString": "1.23"})
    )

    async def run():
        host = PluginManager(home, builtins=REPO / "plugins")
        await host.start()
        try:
            assert not host.get(ID).enabled
            await host.configure(
                ID,
                dict(
                    app_path=str(app),
                    copilot_bridge_enabled=True,
                    copilot_base_url=gateway,
                    copilot_model_catalog_json=str(home / "models.json"),
                ),
                [],
            )
            await host.enable(ID, True)
            panel = host.get(ID).instance.get_status_panel()
            assert "1.23" in panel["summary"] and "待检测" in panel["summary"]
            for action in ("probe_desktop", "sync_copilot_bridge", "sync_codex_squads"):
                assert (await host.action(ID, action))["ok"]
            assert not codex_catalog.provider_for(MODEL)
            registry = home / "runtime/codex_provider.json"
            assert not registry.exists()
            # Models are still discoverable when the host operator configures
            # the provider; the plugin is not the owner of this routing.
            owner_config = f"""
[runtimes.codex.provider]
name = "codex-copilot"
base_url = "{gateway}"
model_catalog_json = "models.json"
"""
            (home / "config.toml").write_text(owner_config)
            assert codex_catalog.provider_for(MODEL)["base_url"] == gateway
            registry.parent.mkdir(exist_ok=True)
            registry.write_text("host-owned sentinel")
            desktop = importlib.import_module(
                host.get(ID).modules.namespace + ".projects.desktop"
            )
            catalog = desktop.catalog()
            assert catalog["provider"]["name"] == "codex-copilot"
            assert (
                dict(
                    id="neko/codex-copilot/" + MODEL,
                    efforts=("high",),
                    display_name="Copilot · " + MODEL,
                    description="Codex · codex-copilot",
                    input_modalities=["text"],
                    default_effort=None,
                )
                in catalog["models"]
            )
            assert all("hidden" not in m["id"] for m in catalog["models"])
            await host.configure(
                ID, {"copilot_model_catalog_json": str(home / "missing.json")}, []
            )
            assert not (await host.action(ID, "sync_copilot_bridge"))["ok"]
            await host.configure(
                ID, {"copilot_model_catalog_json": str(home / "models.json")}, []
            )
            assert (await host.action(ID, "sync_copilot_bridge"))["ok"]
            assert registry.read_text() == "host-owned sentinel"
            await host.configure(ID, {"copilot_bridge_enabled": False}, [])
            await host.enable(ID, False)
            assert registry.read_text() == "host-owned sentinel"
            assert (home / "config.toml").read_text() == owner_config
            assert codex_catalog.provider_for(MODEL)["base_url"] == gateway
        finally:
            await host.close()

    asyncio.run(run())


@pytest.mark.parametrize("url", [
    "https://example.org/v1", "https://localhost.example.org", "https://127.0.0.1@example.org",
    "http://user@localhost", "http://[::1]:65536", "http://127.0.0.1:0", "file:///tmp/bridge",
])
def test_bridge_rejects_non_loopback_before_network(home, monkeypatch, url):
    from types import SimpleNamespace

    from neko_plugin_sdk import PluginContext, RuntimeExecutionPort

    monkeypatch.syspath_prepend(str(REPO))
    companion = importlib.import_module(f"plugins.{ID}.plugin").Companion
    cfg = dict(copilot_base_url=url, copilot_bridge_enabled=True,
               copilot_model_catalog_json=str(home / "models.json"))
    plugin = companion(PluginContext(ID, cfg, {}, None, data_dir=home))
    with pytest.raises(ValueError):
        plugin.validate_config(cfg)

    async def forbidden(*args, **kwargs):
        pytest.fail("invalid bridge URL reached network")

    plugin.ctx.http = SimpleNamespace(get=forbidden)
    plugin.ctx.runtime = RuntimeExecutionPort()
    assert not asyncio.run(plugin.sync_copilot_bridge()).ok
    assert not (home / "runtime/codex_provider.json").exists()


def test_node_to_projects(home, gateway):
    import httpx

    plugin = f"{gateway}/api/plugins/{ID}"
    httpx.patch(
        plugin + "/config", json={"config": {"copilot_bridge_enabled": False}}
    ).raise_for_status()
    assert httpx.post(plugin + "/enable").json()["status"] == "active"
    repo = home / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--no-gpg-sign",
            "--allow-empty",
            "-qm",
            "base",
        ],
        cwd=repo,
        check=True,
    )

    def rpc(*calls):
        frames = [
            dict(jsonrpc="2.0", id=i, method=method, params=params)
            for i, (method, params) in enumerate(calls)
        ]
        output = subprocess.check_output(
            ["node", str(PACKAGE / "mcp_bridge.mjs")],
            text=True,
            input="".join(json.dumps(f) + "\n" for f in frames),
            timeout=10,
            env={"PATH": os.environ["PATH"], "NEKO_AGENT_URL": gateway},
        )
        return [json.loads(line)["result"] for line in output.splitlines()]

    def call(tool, **args):
        return "tools/call", dict(name="neko_projects.squad_" + tool, arguments=args)

    init, listing, created = rpc(
        ("initialize", {}),
        ("tools/list", {}),
        call("init", title="Test", repo_path=str(repo)),
    )
    assert init["serverInfo"]["name"] == ID
    names = {t["name"] for t in listing["tools"]}
    assert all(
        "neko_projects.squad_" + name in names
        for name in (
            "init",
            "state",
            "dispatch",
            "status",
            "integrate",
            "inspect",
            "close",
            "by_thread",
            "messages",
            "steer",
            "message",
            "list",
            "delete",
            "sync",
            "import",
            "candidates",
            "desktop_sidebar",
        )
    )
    assert not created["isError"], created
    pid = created["structuredContent"]["summary"]["id"]
    updated, conflict, read, invalid, closed, active = rpc(
        call("state", project_id=pid, expected_revision=1, patch={"intent": "test"}),
        call("state", project_id=pid, expected_revision=1, patch={"intent": "stale"}),
        call("status", project_id=pid),
        call("status", project_id="../settings"),
        call("close", project_id=pid, expected_revision=2),
        call("list"),
    )
    assert not updated["isError"]
    assert conflict["isError"] and "409" in str(conflict)
    assert read["structuredContent"]["state"]["intent"] == "test"
    assert invalid["isError"] and not closed["isError"]
    assert active["structuredContent"]["items"] == []


def test_desktop_stdio_through_plugin_gateway(home, gateway, monkeypatch):
    import httpx

    from backend.runtime import runners

    monkeypatch.setattr(config, "AGY_BIN", "")
    monkeypatch.setattr(config, "CLAUDE_BIN", "")
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "tiny")
    plugin = f"{gateway}/api/plugins/{ID}"
    httpx.patch(
        plugin + "/config",
        json={
            "config": {
                "copilot_bridge_enabled": False,
                "codex_desktop_sync": False,
            }
        },
    ).raise_for_status()
    httpx.post(plugin + "/enable").raise_for_status()
    calls = []

    async def execute(task, context, progress, cancel, **callbacks):
        calls.append((task, context))
        await callbacks["on_delta"]("第一行\n")
        await callbacks["on_delta"]("第二行")
        return runners.RunnerResult("第一行\n第二行")

    manager.host().get(ID).instance.ctx.runtime.executor = execute
    script = """
import { createInterface } from "node:readline";
import { spawn } from "node:child_process";
import assert from "node:assert/strict";
const child = spawn(process.argv[1], ["app-server"]);
const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
const next = async () => JSON.parse((await lines.next()).value);
async function call(id, method, params) {
  child.stdin.write(JSON.stringify({ id, method, params }) + "\\n");
  const msg = await next();
  assert.equal(msg.id, id);
  assert.ok(!msg.error, JSON.stringify(msg));
  return msg.result;
}
try {
  const model = "neko/ollama/tiny";
  const models = await call(1, "model/list", {});
  assert.ok(models.data.some(m => m.id === model));
  const { thread } = await call(2, "thread/start", { model, cwd: process.cwd() });
  assert.equal((await next()).method, "thread/started");
  const threadId = thread.id;
  await call(3, "turn/start", { threadId, input: [{ type: "text", text: "消息" }] });
  const chunks = [];
  for (;;) {
    const { method, params } = await next();
    if (method === "item/agentMessage/delta") chunks.push(params.delta);
    if (method === "turn/completed") {
      assert.equal(params.turn.status, "completed");
      break;
    }
  }
  assert.deepEqual(chunks, ["第一行\\n", "第二行"]);
  const resumed = await call(4, "thread/resume", { threadId });
  assert.equal(resumed.thread.turns[0].items[1].text, chunks.join(""));
  const page = await call(5, "thread/list", {});
  assert.equal(page.data[0].id, threadId);
} finally { child.stdin.end(); }
"""
    subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            script,
            str(PACKAGE / "desktop_app_server.mjs"),
        ],
        cwd=home,
        timeout=15,
        check=True,
        env={
            "PATH": os.environ["PATH"],
            "NEKO_AGENT_URL": gateway,
            "NEKO_REAL_CODEX_BIN": str(REPO / "tests/native-codex.mjs"),
        },
    )
    (call,) = calls
    assert call[0]["target_provider"] == "ollama"
    assert call[0]["target_model"] == "tiny"
    assert call[1] == [dict(role="user", content="消息")]


@pytest.mark.parametrize("override", [True, False])
def test_squad_sources_in_clean_home(home, gateway, monkeypatch, override):
    import httpx

    plugin = f"{gateway}/api/plugins/{ID}"
    httpx.patch(
        plugin + "/config", json={"config": {"copilot_bridge_enabled": False}}
    ).raise_for_status()
    httpx.post(plugin + "/enable").raise_for_status()
    default = home / ".codex/squads-v2"
    default.mkdir(parents=True)
    explicit = home / "squads"
    explicit.mkdir()
    if not override:
        monkeypatch.delenv("NEKO_CODEX_SQUADS_DIR")
    response = httpx.get(plugin + "/api/projects/codex-candidates")
    assert response.json()["source_dir"] == str(explicit if override else default)
