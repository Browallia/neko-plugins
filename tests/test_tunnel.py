import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from conftest import STRONG, TUNNEL, TUNNEL_TOKEN, enable, new_host

NAMED = {
    "mode": "cloudflare_named",
    "cloudflare_tunnel_token": TUNNEL_TOKEN,
    "cloudflare_public_hostname": "https://neko.example.com",
}
QUICK = {"mode": "cloudflare_quick", "acknowledge_quick_ephemeral": True}
TAIL = {"mode": "tailscale_serve"}
START = "start_tunnel"


@pytest.fixture
def fake_bin(root, monkeypatch):
    target = root / "bin"
    target.mkdir()
    script = Path(__file__).with_name("fake_cli.py").read_text()
    for name in ("cloudflared", "tailscale"):
        path = target / name
        path.write_text(f"#!{sys.executable}\n" + script)
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(target) + os.pathsep + os.environ["PATH"])
    for key in (
        "AGENT_TOKEN",
        "PERSONAL_AGENT_TOKEN",
        "DEEPSEEK_API_KEY",
        "HTTPS_PROXY",
    ):
        monkeypatch.setenv(key, STRONG)
    return target


async def phase(plugin, expected):
    async with asyncio.timeout(8):
        while plugin.state.phase != expected:
            if plugin.state.phase in {"degraded", "error"}:
                pytest.fail(f"{plugin.state} {plugin.logs}")
            await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    ("token", "settings", "error"),
    [
        ("", NAMED, "AGENT_TOKEN"),
        ("", QUICK, "AGENT_TOKEN"),
        ("", TAIL, "AGENT_TOKEN"),
        ("123456", NAMED, "足够强"),
        ("123456", QUICK, "足够强"),
        (STRONG, {"mode": "cloudflare_quick"}, "确认"),
        (STRONG, {**NAMED, "cloudflare_tunnel_token": ""}, "Tunnel Token"),
        (
            STRONG,
            {**NAMED, "cloudflare_tunnel_token": "invalid-opaque-token-for-test"},
            "格式无效",
        ),
    ],
)
def test_gates_before_spawn(root, fake_bin, token, settings, error):
    async def scenario():
        host = await new_host(root, token)
        try:
            await enable(host, TUNNEL)
            await host.configure(TUNNEL, settings, [])
            result = await host.action(TUNNEL, START)
            assert not result["ok"] and error in result["error"]
            assert not (fake_bin / "calls").exists()
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("override", ["/bin/sh", "symlink"])
def test_reject_arbitrary_binary(root, fake_bin, override):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            path = override
            if path == "symlink":
                path = root / "tailscale"
                path.symlink_to(fake_bin / "tailscale")
            with pytest.raises(ValueError, match="PATH"):
                plugin.validate_config(
                    dict(plugin.ctx.config, binary_override=str(path))
                )
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("settings", "expected", "token"),
    [
        (QUICK, "https://mock-cat-1234.trycloudflare.com", STRONG),
        (NAMED, "https://neko.example.com", STRONG),
        (TAIL, "https://mock-node.example.ts.net", "123456"),
    ],
)
def test_driver_lifecycle_with_host_watchdog(root, fake_bin, settings, expected, token):
    async def scenario():
        host = await new_host(root, token)
        try:
            plugin = await enable(host, TUNNEL)
            await host.configure(TUNNEL, settings, [])
            assert (await host.action(TUNNEL, START))["ok"]
            await phase(plugin, "running")
            panel = host.public(host.get(TUNNEL))["status_panel"]
            assert panel["access_url"]["url"] == expected
            assert panel["access_url"]["show_qr"]
            assert panel["access_url"]["ephemeral"] == (settings == QUICK)
            binding = host.binding("plugin__neko-plugin-tunnel__tunnel_get_access_url")
            link = await host.invoke(
                "plugin__neko-plugin-tunnel__tunnel_get_access_url", {}, binding
            )
            assert link["url"] == expected
            if settings == NAMED:
                assert "[已脱敏]" in str(panel["logs"])
                assert TUNNEL_TOKEN not in json.dumps(panel, ensure_ascii=False)
                assert (
                    TUNNEL_TOKEN
                    not in (root / "plugin_data" / TUNNEL / "config.json").read_text()
                )
                assert (
                    root / "plugin_secrets" / f"{TUNNEL}.json"
                ).stat().st_mode & 0o777 == 0o600
            if settings == TAIL:
                assert any("强度较低" in item["text"] for item in panel["alerts"])
            pid = int((fake_bin / "pid").read_text())
            if settings == NAMED:
                await host.close()
            else:
                await host.enable(TUNNEL, False)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            assert not list((root / "plugin_data" / TUNNEL / "runtime").glob("cf-*"))
            if settings == TAIL:
                assert not (fake_bin / "mapping.json").exists()
                assert "reset" not in (fake_bin / "calls").read_text()
                assert '"off"' not in (fake_bin / "calls").read_text()
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("behavior", "settings", "final"),
    [
        ("bad-token", NAMED, "error"),
        ("crash", QUICK, "degraded"),
    ],
)
def test_cloudflare_retry_and_invalid_credentials(
    root, fake_bin, behavior, settings, final
):
    (fake_bin / "behavior").write_text(behavior)

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            await host.configure(TUNNEL, settings | {"max_restart_attempts": 1}, [])
            assert (await host.action(TUNNEL, START))["ok"]
            await phase(plugin, final)
            calls = (fake_bin / "calls").read_text().splitlines()
            assert len(calls) == (1 if final == "error" else 2)
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("behavior", ["logged-out", "no-certs", "occupied"])
def test_tailscale_missing_prerequisite(root, fake_bin, behavior):
    (fake_bin / "behavior").write_text(behavior)
    if behavior == "occupied":
        (fake_bin / "mapping.json").write_text(
            json.dumps({"TCP": {"443": {"HTTPS": True}}})
        )

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            result = await host.action(TUNNEL, START)
            if behavior == "occupied":
                await phase(plugin, "error")
                assert "已有" in plugin.state.last_error
            else:
                assert not result["ok"]
            assert not (fake_bin / "calls").exists()
        finally:
            await host.close()

    asyncio.run(scenario())


def test_autostart_applies_gate_after_reload(root, fake_bin):
    async def scenario():
        host = await new_host(root, "123456")
        try:
            await enable(host, TUNNEL)
            await host.configure(TUNNEL, QUICK | {"auto_start": True}, [])
            await host.reload(TUNNEL)
            assert host.get(TUNNEL).instance.state.phase == "error"
            assert not (fake_bin / "calls").exists()
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("mode", "remote_status", "sse"),
    [
        ("cloudflare_named", 401, "warn"),
        ("cloudflare_named", 200, "fail"),
        ("cloudflare_quick", 401, "fail"),
    ],
)
def test_health_checks_without_credentials(
    root, fake_bin, monkeypatch, mode, remote_status, sse
):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            await host.configure(
                TUNNEL, NAMED if mode == "cloudflare_named" else QUICK, []
            )
            assert (await host.action(TUNNEL, START))["ok"]
            await phase(plugin, "running")
            requests = []

            def send(request):
                requests.append(request)
                assert "authorization" not in request.headers
                if request.url.path == "/manifest.webmanifest":
                    return httpx.Response(200, json={"name": "Neko"})
                if request.url.scheme == "https":
                    return httpx.Response(
                        remote_status, headers={"content-encoding": "gzip"}
                    )
                return httpx.Response(401)

            client = httpx.AsyncClient

            def mock_client(**opts):
                assert opts == {
                    "trust_env": False,
                    "follow_redirects": False,
                    "verify": True,
                }
                return client(**opts, transport=httpx.MockTransport(send))

            monkeypatch.setattr(httpx, "AsyncClient", mock_client)
            result = await host.action(TUNNEL, "run_health_check")
            checks = {item["id"]: item["status"] for item in result["data"]["checks"]}
            assert checks == {
                "env": "pass",
                "auth": "pass",
                "local": "pass",
                "https": "pass",
                "auth_boundary": "pass" if remote_status == 401 else "fail",
                "sse": sse,
            }
            assert {request.url.scheme for request in requests} == {"http", "https"}
            assert TUNNEL_TOKEN not in json.dumps(result)
        finally:
            await host.close()

    asyncio.run(scenario())


def test_changes_stop_old_driver_and_enforce_new_gate(root, fake_bin):
    async def scenario():
        host = await new_host(root, "123456")
        try:
            plugin = await enable(host, TUNNEL)
            assert (await host.action(TUNNEL, START))["ok"]
            await phase(plugin, "running")
            pid = int((fake_bin / "pid").read_text())
            await host.configure(TUNNEL, QUICK, [])
            assert plugin.state.phase == "error"
            assert "足够强" in plugin.state.last_error
            assert "access_url" not in plugin.get_status_panel()
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            assert not (fake_bin / "mapping.json").exists()
        finally:
            await host.close()

    asyncio.run(scenario())


def test_watchdog_cleans_up_after_abrupt_host_exit(root, fake_bin):
    import signal
    import subprocess
    import time

    # This separate process owns a temporary database and the watchdog's pipe.
    script = """
import asyncio
import sys
from pathlib import Path

from conftest import TUNNEL, enable, new_host
from backend.core import config, storage

async def main():
    root = Path(sys.argv[1])
    config.ROOT = storage.ROOT = root
    storage.MEM = root / "memory"
    host = await new_host(root)
    plugin = await enable(host, TUNNEL)
    await host.configure(TUNNEL, {
        "mode": "cloudflare_quick", "acknowledge_quick_ephemeral": True
    }, [])
    assert (await host.action(TUNNEL, "start_tunnel"))["ok"]
    while plugin.state.phase != "running":
        await asyncio.sleep(0.02)
    print("ready", flush=True)
    await asyncio.Future()

asyncio.run(main())
"""
    from conftest import HOST

    env = dict(
        os.environ, PYTHONPATH=os.pathsep.join((str(HOST), str(Path(__file__).parent)))
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, str(root)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            import select

            assert select.select([child.stdout], [], [], 10)[0]
            output = child.stdout.readline()
            assert output.strip() == "ready", (
                child.stderr.read() if child.poll() is not None else output
            )
            pid = int((fake_bin / "pid").read_text())
            child.send_signal(signal.SIGKILL)
            child.wait(timeout=5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                pytest.fail("隧道进程在宿主 SIGKILL 后仍存在")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)

    async def verify():
        host = await new_host(root)
        try:
            assert host.get(TUNNEL).instance.state.phase == "stopped"
            assert not list((root / "plugin_data" / TUNNEL / "runtime").glob("cf-*"))
        finally:
            await host.close()

    asyncio.run(verify())
