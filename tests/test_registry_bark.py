import asyncio
import hashlib
import importlib.util
import json

import httpx
import pytest
from conftest import APPLE, BARK, HOST, REPO, TUNNEL, enable, new_host

from backend.plugins import installer
from backend.plugins.manifest import HOST_VERSION, load_manifest


def test_registry_integrity_and_reproducibility():
    assert HOST_VERSION in {"0.6.0", "0.7.0"}
    spec = importlib.util.spec_from_file_location(
        "build_registry", REPO / "scripts/build_registry.py"
    )
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    raw = (REPO / "registry.json").read_bytes()
    entries = installer.registry_entries(raw)
    assert set(entries) == {BARK, TUNNEL, APPLE}
    for key, item in entries.items():
        package = REPO / "plugins" / key
        manifest = (
            json.loads((package / "plugin.json").read_bytes())
            if key == APPLE and HOST_VERSION == "0.6.0"
            else load_manifest(package)
        )
        data = (REPO / item["download_url"]).read_bytes()
        assert builder.build_archive(package) == data
        assert manifest["version"] == item["latest_version"]
        assert hashlib.sha256(data).hexdigest() == item["sha256"]
        assert installer.pick_package(installer.archive_files(data), key)[
            1
        ] == installer.package_files(package)


def test_registry_rejects_duplicate_entries():
    index = json.loads((REPO / "registry.json").read_bytes())
    index["plugins"].append(index["plugins"][0])
    with pytest.raises(installer.SourceError):
        installer.registry_entries(json.dumps(index))


@pytest.mark.parametrize("kind", ["local", "registry"])
def test_host_installation_for_both_plugins(root, kind):
    async def scenario():
        host = await new_host(root)
        try:
            assert {
                item["id"] for item in await host.registry(str(REPO / "registry.json"))
            } == {BARK, TUNNEL, APPLE}
            await enable(host, BARK, kind)
            tunnel = await enable(host, TUNNEL, kind)
            assert len(tunnel.get_status_panel()["checklist"]) == 6
            assert host.get(TUNNEL).origin["kind"] == kind
            assert host.get(BARK).origin["kind"] == kind
        finally:
            await host.close()

    asyncio.run(scenario())


def test_bark_matches_host_and_sends_mock_notification(root):
    assert installer.package_files(HOST / "plugins" / BARK) == installer.package_files(
        REPO / "plugins" / BARK
    )

    async def scenario():
        host = await new_host(root)
        try:
            bark = await enable(host, BARK)
            key = "test-device-key-9087"
            await host.configure(
                BARK, {"device_key": key, "quiet_hours_enabled": False}, []
            )
            seen = []

            def request_handler(request):
                seen.append((request.url.host, json.loads(request.content)))
                return httpx.Response(200, json={"code": 200})

            await bark.client.aclose()
            bark.client = httpx.AsyncClient(
                transport=httpx.MockTransport(request_handler), trust_env=False
            )
            result = await host.action(BARK, "test_connection")
            assert result["ok"]
            assert seen[0][0] == "api.day.app"
            assert seen[0][1]["device_key"] == key
            assert key not in json.dumps(host.public(host.get(BARK)))
            assert key not in (root / "plugin_data" / BARK / "config.json").read_text()
        finally:
            await host.close()

    asyncio.run(scenario())
