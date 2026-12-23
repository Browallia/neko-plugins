import asyncio
import json
import secrets
import stat
import tomllib

import httpx
import pytest
from conftest import enable, new_host

from backend.plugins.secrets import redact
from backend.runtime.provider_registry import registry

PLUGIN = "neko-plugin-custom-providers"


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


def mock_client(monkeypatch, handler):
    client = httpx.AsyncClient

    def make(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", make)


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
            mock_client(monkeypatch, handler)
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
            await registry.refresh_provider(e["id"])
            assert registry.plugin_routes()[e["id"]] == ["sample", "model-a"]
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
            await registry.refresh_provider(e["id"])
            r = registry.get(e["id"])
            assert [
                (m.id, m.context_window, m.reasoning_efforts) for m in r.models
            ] == [("sample", 23456, ("high",))]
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
