import asyncio
import json
import re
import secrets
import shutil
import stat
import tomllib

import httpx
import pytest
from conftest import REPO, enable, mock_outbound, new_host

from backend.plugins.secrets import redact
from backend.runtime.provider_registry import registry

PLUGIN = "neko-plugin-custom-providers"


@pytest.mark.parametrize("document", ["README.md", "docs/index.md"])
def test_documented_provider_drafts(root, document):
    text = (REPO / "plugins" / PLUGIN / document).read_text(encoding="utf-8")
    blocks = [
        json.loads(block)
        for block in re.findall(r"^ *```json\n(.*?)^ *```$", text, re.M | re.S)
    ]
    drafts = [block for block in blocks if isinstance(block, list)]
    assert len(drafts) == 5
    (catalog,) = [block for block in blocks if isinstance(block, dict)]
    catalog_path = root / "codex-models.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            settings = {"allow_loopback_http": True}
            entries = []
            for draft in drafts:
                for raw in draft:
                    raw["base_url"] = raw["base_url"].replace("<port>", "12345")
                    discovery = raw["model_discovery"]
                    if discovery["mode"] == "catalog_file":
                        # Follow the guide: substitute a real file before validation.
                        assert discovery["catalog_file"] == "/path/to/codex-models.json"
                        discovery["catalog_file"] = str(catalog_path)
                plugin.store.check(draft, config=settings)
                entries.extend(draft)
            assert len(plugin.store.check(entries, config=settings)) == 5
        finally:
            await manager.close()

    asyncio.run(run())


def entry(protocol="openai-chat", **extra):
    return dict(
        {
            "id": "my-gateway",
            "protocol": protocol,
            "base_url": "https://example.com/v1",
            "model_discovery": {"mode": "static_list", "static_models": ["sample"]},
        },
        **extra,
    )


def mock_client(monkeypatch, plugin, handler):
    mock_outbound(monkeypatch, plugin.ctx.http, handler, dns={"example.com": ["1.1.1.1"]})


def test_discovery_and_credentials(root, monkeypatch):
    secret, extra = secrets.token_hex(16), secrets.token_urlsafe(16)
    down = False

    def handler(request):
        assert request.headers["Authorization"] == "Bearer " + secret
        assert (
            request.headers["X-Private"] == extra
            and request.headers["X-Client"] == "example"
        )
        assert request.url.path == "/v1/models"
        return httpx.Response(
            503 if down else 200, json={"data": [{"id": "model-a"}, {"id": "other"}]}
        )

    async def run():
        nonlocal down
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(monkeypatch, plugin, handler)
            name = "provider_my-gateway_api_key"
            ref = "provider_my-gateway_header"
            e = entry(
                auth={"type": "api_key", "secret_name": name},
                custom_headers={"X-Client": "example"},
                custom_header_secrets={"X-Private": ref},
                model_discovery={
                    "mode": "models_endpoint",
                    "include_regex": "^model-",
                    "default_model": "sample",
                },
            )
            await plugin.ctx.secret_vault.set(ref, extra)
            await manager.configure(
                PLUGIN,
                {
                    "quick_edit_json": json.dumps([e]),
                    "credential_name": name,
                    "credential_value": secret,
                },
                [],
            )
            await manager.action(PLUGIN, "import_from_config")
            assert registry.plugin_routes()[e["id"]] == ["sample", "model-a"]
            check, = plugin.get_status_panel()["checklist"]
            assert check["detail"] == "OpenAI 兼容（聊天接口） · 正常 · 2 个模型"
            down = True
            health = await registry.refresh_provider(e["id"])
            assert health.status == "degraded" and registry.plugin_routes()[
                e["id"]
            ] == ["sample", "model-a"]
            for path in [plugin.store.path, plugin.store.path.parent / "config.json"]:
                text = path.read_text()
                assert secret not in text and extra not in text
            assert stat.S_IMODE(plugin.store.path.stat().st_mode) == 0o600
            assert (
                stat.S_IMODE(
                    (root / "plugin_secrets" / (PLUGIN + ".json")).stat().st_mode
                )
                == 0o600
            )
            assert redact(secret + extra) == "[已脱敏][已脱敏]"
            await manager.configure(PLUGIN, {}, ["credential_value"])
            assert plugin.ctx.secret_vault.get(name) == secret
            await manager.enable(PLUGIN, False)
            assert e["id"] not in registry.snapshot()
            await manager.enable(PLUGIN, True)
            assert manager.get(PLUGIN).instance.ctx.secret_vault.get(ref) == extra
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("wire", ["chat", "responses"])
@pytest.mark.parametrize("auth_type", ["none", "api_key", "custom_headers"])
def test_codex_catalog_auth_and_isolation(root, monkeypatch, wire, auth_type):
    home = root / "home"
    monkeypatch.setenv("HOME", str(home))
    sentinel = home / ".codex" / "config.toml"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("unchanged")
    stamp = sentinel.stat().st_mtime_ns
    catalog = root / "example.json"
    catalog.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "sample",
                        "context_window": 23456,
                        "supported_reasoning_levels": [{"effort": "high"}],
                    },
                    {"slug": "hidden", "visibility": "hidden"},
                ]
            }
        )
    )

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            name = "provider_my-gateway_example"
            value = secrets.token_urlsafe(16)
            e = entry(
                "codex-cli-profile",
                auth={
                    "type": auth_type,
                    **({"secret_name": name} if auth_type == "api_key" else {}),
                },
                model_discovery={"mode": "catalog_file", "catalog_file": str(catalog)},
                protocol_options={"wire_api": wire},
            )
            if auth_type == "custom_headers":
                e["custom_header_secrets"] = {"X-Access": name}
            await plugin.ctx.secret_vault.set(name, value)
            await plugin._save([e])
            r = registry.get(e["id"])
            assert [
                (m.id, m.context_window, m.reasoning_efforts) for m in r.models
            ] == [("sample", 23456, ("high",))]
            assert r.adapter.profile.models == r.models
            profile = r.adapter._codex_home()
            conf = tomllib.loads((profile / "config.toml").read_text())
            upstream = conf["model_providers"]["custom"]
            assert upstream["wire_api"] == wire and not upstream["requires_openai_auth"]
            assert ("env_key" in upstream) == (auth_type == "api_key")
            env = r.adapter._env()
            assert env["CODEX_HOME"] == str(profile) and value not in str(conf)
            assert (value in env.values()) == (auth_type != "none")
            assert secret_vars(env) == set(conf["shell_environment_policy"]["exclude"])
            await plugin.invoke_tool("custom_provider_delete", {"id": e["id"]})
            assert not profile.exists()
            assert (
                sentinel.stat().st_mtime_ns == stamp
                and sentinel.read_text() == "unchanged"
            )
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("trigger", ["poll", "tool", "settings", "in_flight"])
def test_codex_health_check_recreates_missing_profile(root, monkeypatch, trigger):
    from backend.runtime.adapters.base import RuntimeHealth
    from backend.runtime.adapters.codex import CodexAppServerAdapter

    probe_started = asyncio.Event()
    finish_probe = asyncio.Event()
    pause_probe = False

    async def probe(adapter):
        home = adapter.profile.codex_home
        if pause_probe:
            probe_started.set()
            await finish_probe.wait()
        if all((home / f).is_file() for f in ("config.toml", "models_catalog.json")):
            return RuntimeHealth(True, "ready", "隔离配置已就绪")
        return RuntimeHealth(False, "unavailable", "隔离配置缺失")

    monkeypatch.setattr(CodexAppServerAdapter, "probe_health", probe)

    async def run():
        nonlocal pause_probe
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN, "registry" if trigger == "tool" else "local")
            pid = "my-gateway"
            await plugin._save([entry("codex-cli-profile")])
            provider = plugin.instances[pid]
            original = provider.create_runner()
            models = provider.models
            home = original.profile.codex_home
            assert registry.plugin_routes()[pid] == ["sample"]

            # A healthy routine refresh reuses the original adapter.
            assert (await registry.refresh_provider(pid)).status == "ready"
            assert provider.create_runner() is original
            shutil.rmtree(home)

            if trigger == "poll":
                assert (await registry.refresh_provider(pid)).status == "unavailable"
                assert provider.create_runner() is original
                assert pid not in registry.plugin_routes()
                assert (await registry.refresh_provider(pid)).status == "ready"
            elif trigger == "settings":
                await manager.action(PLUGIN, "health_check_all")
            else:
                if trigger == "in_flight":
                    pause_probe = True
                    pending = asyncio.create_task(registry.refresh_provider(pid))
                    await asyncio.wait_for(probe_started.wait(), 2)
                    explicit = asyncio.create_task(
                        plugin.invoke_tool("custom_provider_test", {"id": pid})
                    )
                    await asyncio.sleep(0)
                    pause_probe = False
                    finish_probe.set()
                    assert (await pending).status == "unavailable"
                    result = await explicit
                else:
                    result = await plugin.invoke_tool("custom_provider_test", {"id": pid})
                assert result == {
                    "ok": True,
                    "status": "ready",
                    "detail": "隔离配置已就绪",
                }

            assert provider.create_runner() is not original
            assert provider.models == models
            assert registry.plugin_routes()[pid] == ["sample"]
            assert (await registry.get_adapter(pid).inner.probe_health()).available
        finally:
            await manager.close()

    asyncio.run(run())


def test_provider_test_redacts_health_detail(root, monkeypatch):
    from backend.runtime.adapters.base import RuntimeHealth
    from backend.runtime.adapters.codex import CodexAppServerAdapter

    registered = "vault-credential"
    unregistered = "sk-proj-" + secrets.token_hex(16)

    async def probe(_):
        return RuntimeHealth(
            False, "unavailable", f"隔离配置缺失 {registered} api_key={unregistered}"
        )

    monkeypatch.setattr(CodexAppServerAdapter, "probe_health", probe)

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            await plugin.ctx.secret_vault.set("provider_my-gateway_api_key", registered)
            await plugin._save([entry("codex-cli-profile")])
            assert await plugin.invoke_tool("custom_provider_test", {"id": "my-gateway"}) == {
                "ok": False,
                "status": "unavailable",
                "detail": "隔离配置缺失 [已脱敏] api_key=[已脱敏]",
            }
        finally:
            await manager.close()

    asyncio.run(run())


def secret_vars(env):
    return {key for key in env if key.startswith("NEKO_CODEX_")}


@pytest.mark.parametrize(
    "bad",
    [
        dict(base_url="http://example.com"),
        dict(base_url="https://user:pw@example.com"),
        dict(custom_headers={"X-Client": "name\ninvalid"}),
        dict(custom_headers={"Host": "example.com"}),
        dict(auth={"type": "api_key", "env_var": "AGENT_TOKEN"}),
        dict(auth={"type": "api_key", "env_var": "AWS_SESSION_TOKEN"}),
    ],
)
def test_invalid_entries_are_not_persisted(root, bad):
    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            with pytest.raises(ValueError):
                await plugin._save([entry(**bad)])
            assert not plugin.store.path.exists() and not plugin.instances
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "field",
    ["id", "base_url", "protocol", "model_discovery", "mode", "static_models", "type"],
)
def test_missing_required_field_is_validation_error(root, field):
    from backend.plugins.manager import PluginError

    async def run():
        manager = await new_host(root)
        try:
            await enable(manager, PLUGIN)
            e = entry(auth={"type": "none"})
            parent = (
                e["model_discovery"]
                if field in ("mode", "static_models")
                else e["auth"]
                if field == "type"
                else e
            )
            del parent[field]
            with pytest.raises(PluginError) as error:
                await manager.configure(
                    PLUGIN, {"quick_edit_json": json.dumps([e])}, []
                )
            assert error.value.status == 400
        finally:
            await manager.close()

    asyncio.run(run())


def test_partial_upsert_preserves_policy_and_credential_binding(root):
    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            e = entry(
                allow_main_chat=False,
                timeout_sec=35,
                custom_header_secrets={"X-Private": "provider_my-gateway_hdr"},
            )
            await plugin._save([e])

            async def patch(**fields):
                await plugin.invoke_tool(
                    "custom_provider_upsert", {"entry": {"id": e["id"], **fields}}
                )

            await patch(base_url="https://EXAMPLE.COM/v1/", display_name="Renamed")
            persisted = plugin.store.load()[e["id"]]
            assert not persisted["allow_main_chat"] and persisted["timeout_sec"] == 35
            for fields in [
                dict(timeout_sec=90),
                dict(allow_main_chat=True),
                dict(protocol="anthropic-messages"),
                dict(
                    model_discovery={
                        "mode": "models_endpoint",
                        "endpoint_path": "/other",
                    }
                ),
            ]:
                with pytest.raises(ValueError):
                    await patch(**fields)
            assert plugin.store.load()[e["id"]] == persisted
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", [ValueError, asyncio.CancelledError])
def test_partial_load_is_detached_and_closed(root, monkeypatch, failure):
    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            await plugin._save([entry()])
            await manager.enable(PLUGIN, False)
            closed = asyncio.Event()
            original = registry.sync_plugin

            async def interrupted(*args):
                await original(*args)
                provider = registry.get("my-gateway").provider

                async def close():
                    closed.set()

                provider.aclose = close
                raise failure()

            monkeypatch.setattr(registry, "sync_plugin", interrupted)
            if failure == asyncio.CancelledError:
                with pytest.raises(failure):
                    await manager.enable(PLUGIN, True)
            else:
                await manager.enable(PLUGIN, True)
            assert closed.is_set() and manager.get(PLUGIN).broken
            assert (
                not registry.get("my-gateway") and "my-gateway" not in registry._pollers
            )
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["disable", "uninstall", "circuit"])
def test_codex_process_reaped_on_retirement(root, monkeypatch, action):
    import os

    from backend.core import config
    from backend.plugins import secrets as host_secrets
    from backend.plugins.manager import FAILURE_LIMIT
    from backend.runtime.adapters.base import RuntimeTurn

    # A real isolated process group: health succeeds, generation stalls in the RPC handshake.
    cli = root / "profile-cli"
    cli.write_text("""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg: continue
    if msg["method"] == "thread/start":
        Path("stream.pid").write_text(str(os.getpid()))
        time.sleep(30)
    result = {"requiresOpenaiAuth": False} if msg["method"] == "account/read" else {}
    print(json.dumps({"id":msg["id"], "result":result}), flush=True)
""")
    cli.chmod(0o700)
    monkeypatch.setattr(config, "CODEX_BIN", str(cli))

    async def run():
        manager = await new_host(root)
        secret = secrets.token_hex(10)
        try:
            plugin = await enable(manager, PLUGIN)
            await plugin._save([entry("codex-cli-profile")])
            adapter = registry.get_adapter("my-gateway")
            assert registry.plugin_routes().get("my-gateway") == ["sample"]
            directory = adapter.profile.codex_home.parent
            (directory / "offline-profile").mkdir()
            turn = RuntimeTurn([], workdir=str(root), model="sample")

            async def consume():
                with pytest.raises(asyncio.CancelledError):
                    async for _ in adapter.stream(turn):
                        pass

            worker = asyncio.create_task(asyncio.to_thread(asyncio.run, consume()))
            async with asyncio.timeout(5):
                marker = root / "stream.pid"
                while not marker.exists() or not marker.read_text():
                    await asyncio.sleep(0.01)
            pgid = int(marker.read_text())
            if action == "disable":
                await manager.enable(PLUGIN, False)
            elif action == "circuit":
                package = manager.get(PLUGIN)
                for _ in range(FAILURE_LIMIT):
                    manager.note_result(package, False)
                await asyncio.gather(*package.provider_drains)
            else:
                for namespace in (
                    PLUGIN + ":vault",
                    PLUGIN + ":profile:offline",
                    "custom-providers:offline",
                ):
                    host_secrets.register(namespace, [secret])
                assert redact(secret) != secret
                await manager.uninstall(PLUGIN)
                assert redact(secret) == secret and not directory.exists()
            with pytest.raises(ProcessLookupError):
                os.killpg(pgid, 0)
            await asyncio.wait_for(worker, 2)
        finally:
            await manager.close()

    asyncio.run(run())


def test_defaults_apply_to_existing_entries_and_empty_refresh_preserves_catalog(
    root, monkeypatch
):
    data = ["first"]

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(monkeypatch, plugin, lambda _: httpx.Response(200, json={"data": data}))
            await plugin._save(
                [
                    entry(
                        badge_color="#123abc",
                        model_discovery={"mode": "models_endpoint"},
                    )
                ]
            )
            await manager.configure(
                PLUGIN, {"default_timeout_sec": 42, "model_cache_ttl_sec": 43}, []
            )
            provider = registry.get("my-gateway").provider
            assert provider.timeout == 42 and provider.refresh_interval == 43
            assert provider.descriptor().badge_color == "#123abc"
            data.clear()
            assert (await registry.refresh_provider("my-gateway")).status == "degraded"
            assert registry.plugin_routes() == {"my-gateway": ["first"]}
        finally:
            await manager.close()

    asyncio.run(run())


def test_auxiliary_opt_in_and_circuit(root, monkeypatch):
    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            await plugin._save([entry()])
            provider = plugin.instances["my-gateway"]
            caps = provider.descriptor().capabilities
            assert (
                not caps.supports_auxiliary
                and caps.supports_main_chat
                and caps.supports_subtasks
            )
            with pytest.raises(ValueError):
                await plugin.invoke_tool(
                    "custom_provider_upsert", {"entry": entry(supports_auxiliary=True)}
                )
            with pytest.raises(ValueError):
                plugin.store.check([entry(supports_auxiliary="true")])
            await plugin._save([entry(supports_auxiliary=True)])
            provider = plugin.instances["my-gateway"]
            assert provider.descriptor().capabilities.supports_auxiliary
            calls = []

            async def fail():
                calls.append(1)
                raise TimeoutError

            with monkeypatch.context() as patch:
                patch.setattr(provider, "_probe", fail)
                for _ in range(4):
                    assert not (await provider.health_check()).available
                assert len(calls) == 2
                generation = provider.generation
                await provider.list_models()
                assert provider.generation == generation
            provider.retry_at = 0
            mock_client(monkeypatch, plugin, lambda _: httpx.Response(405))
            assert (await provider.health_check()).available
            assert not provider.failures
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("protocol", ["openai-chat", "codex-cli-profile"])
def test_legacy_aux_turn_declined_before_io(root, protocol, monkeypatch):
    from neko_plugin_sdk import RuntimeTurn

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            await plugin._save([entry(protocol)])
            provider = plugin.instances["my-gateway"]
            runner = provider.create_runner()
            marker = object()

            class FakeAdapter:
                def stream(self, turn, cancel_event):
                    return marker

            monkeypatch.setattr(runner, "runner", FakeAdapter())
            turn = RuntimeTurn(
                [], model="sample", auxiliary=True, stream_response=False
            )
            events = [e async for e in runner.stream(turn)]
            assert events[0].value == {"exit_code": 1, "skipped": "auxiliary_disabled"}
            assert runner.stream(RuntimeTurn([], auxiliary=True)) is marker
            assert runner.stream(RuntimeTurn([], stream_response=False)) is marker
        finally:
            await manager.close()

    asyncio.run(run())


def test_cold_codex_probe_retries_and_allows_slow_start(root, monkeypatch):
    from backend.runtime.adapters.base import RuntimeHealth
    from backend.runtime.adapters.codex import CodexAppServerAdapter

    attempts = []

    async def cold_probe(adapter):
        attempts.append(1)
        if len(attempts) == 1:
            raise TimeoutError
        await asyncio.sleep(4.1)
        return RuntimeHealth(True, "ready")

    monkeypatch.setattr(CodexAppServerAdapter, "probe_health", cold_probe)

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            await plugin._save([entry("codex-cli-profile")])
            assert len(attempts) == 2
            assert registry.get("my-gateway").health.available
            assert plugin.instances["my-gateway"].failures == 0
        finally:
            await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "action",
    ["health_check_all", "refresh_all_models", "custom_provider_test", "rotate"],
)
def test_manual_recovery_clears_both_cooldowns(root, monkeypatch, action):
    import time

    name = "provider_my-gateway_api_key"
    old, new = secrets.token_hex(16), secrets.token_hex(16)
    item = entry(
        auth={"type": "api_key", "secret_name": name},
        model_discovery={"mode": "models_endpoint"},
    )
    attempts = []

    def request(req):
        attempts.append(req.headers["Authorization"])
        if len(attempts) <= 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"data": [{"id": "sample"}]})

    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            mock_client(monkeypatch, plugin, request)
            await plugin.ctx.secret_vault.set(name, old)
            await plugin._save([item])
            pid = item["id"]
            await registry.refresh_provider(pid)
            provider = plugin.instances[pid]
            assert provider.retry_at > time.monotonic()
            await registry.refresh_provider(pid)
            assert len(attempts) == 2
            if action == "rotate":
                await manager.configure(
                    PLUGIN,
                    {
                        "quick_edit_json": json.dumps([item]),
                        "credential_name": name,
                        "credential_value": new,
                    },
                    [],
                )
                assert (await plugin.import_from_config()).ok
            elif action == "custom_provider_test":
                assert (await plugin.invoke_tool(action, {"id": pid}))["ok"]
            else:
                assert (await getattr(plugin, action)()).ok
            assert attempts == ["Bearer " + old] * 2 + [
                "Bearer " + (new if action == "rotate" else old)
            ]
            assert plugin.instances[pid] is not provider
            assert not plugin.instances[pid].retry_at
            assert registry.get(pid).health.available
            for _ in range(5):
                provider.record_failure()
            assert 590 < provider.retry_at - time.monotonic() <= 600
        finally:
            await manager.close()

    asyncio.run(run())


def test_unauthenticated_aux_binding_is_settings_only(root):
    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            item = entry(supports_auxiliary=True)
            await plugin._save([item])
            for change in [
                {"base_url": "https://other.example/v1"},
                {"protocol": "openai-responses"},
                {"custom_headers": {"X-Route": "other"}},
                {
                    "model_discovery": {
                        "mode": "static_list",
                        "static_models": ["other"],
                    }
                },
                {"model_discovery": {"mode": "models_endpoint"}},
            ]:
                with pytest.raises(ValueError):
                    await plugin.invoke_tool(
                        "custom_provider_upsert",
                        {"entry": {"id": item["id"], **change}},
                    )
            assert (
                plugin.instances[item["id"]].entry
                == plugin.store.check([item])[item["id"]]
            )
        finally:
            await manager.close()

    asyncio.run(run())


def test_provider_deleted_while_manual_probe_waits_for_lock(root):
    async def run():
        manager = await new_host(root)
        try:
            plugin = await enable(manager, PLUGIN)
            await plugin._save([entry()])
            async with plugin.lock:
                check = asyncio.create_task(
                    plugin.invoke_tool("custom_provider_test", {"id": "my-gateway"})
                )
                refresh = asyncio.create_task(plugin.refresh_all_models())
                await asyncio.sleep(0)
                assert not check.done() and not refresh.done()
                await plugin._save([])
            assert await check == {"ok": False}
            assert (await refresh).ok
            assert not plugin.instances
        finally:
            await manager.close()

    asyncio.run(run())
