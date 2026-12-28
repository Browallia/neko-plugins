import asyncio
import json
import os
import signal
import sys
from pathlib import Path

import httpx
import pytest
from conftest import STRONG, TUNNEL, TUNNEL_TOKEN, enable, mock_outbound, new_host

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
        ("", NAMED, "Neko 访问口令"),
        ("", QUICK, "Neko 访问口令"),
        ("", TAIL, "Neko 访问口令"),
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


@pytest.mark.parametrize(
    "override", ["/bin/sh", "tailscale", "missing", "nonexec", "directory", "loop"]
)
def test_reject_invalid_binary_at_preflight(root, fake_bin, override):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            path = override
            if override in {"missing", "nonexec", "directory", "loop"}:
                path = root / "tailscale"
                if override == "nonexec":
                    path.touch(mode=0o600)
                elif override == "directory":
                    path.mkdir()
                elif override == "loop":
                    path.symlink_to(path)
            config = dict(plugin.ctx.config, binary_override=str(path))
            plugin.validate_config(config)
            with pytest.raises(ValueError, match="自定义路径"):
                plugin.preflight(plugin.make_driver(config), config, {})
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("settings", "name"), [(NAMED, "cloudflared"), (TAIL, "tailscale")]
)
def test_binary_override_symlink_outside_path_with_host_watchdog(
    root, fake_bin, settings, name
):
    cellar = root / "homebrew" / "Cellar" / name / "current"
    cellar.mkdir(parents=True)
    executable = cellar / f"{name}-versioned"
    executable.write_text(
        (fake_bin / name)
        .read_text()
        .replace("name = Path(sys.argv[0]).name", f"name = {name!r}")
    )
    executable.chmod(0o755)
    link = root / "homebrew" / "bin" / name
    link.parent.mkdir()
    link.symlink_to(executable)

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL, "registry")
            await host.configure(TUNNEL, settings | {"binary_override": str(link)}, [])
            config = plugin.ctx.config
            driver = plugin.make_driver(config)
            assert driver.binary_path(config) == str(executable)
            assert (
                plugin.preflight(driver, config, plugin.ctx.secrets)
                == "http://127.0.0.1:18080"
            )
            result = await host.action(TUNNEL, START)
            assert result["ok"], result
            await phase(plugin, "running")
            assert (cellar / "calls").exists()
            assert not (fake_bin / "calls").exists()
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("override", [False, True])
def test_missing_cli_keeps_status_panel_available_after_reload(
    root, monkeypatch, override
):
    monkeypatch.setenv("PATH", str(root / "empty-path"))
    monkeypatch.setenv("HOME", str(root))

    async def scenario():
        host = await new_host(root)
        try:
            await enable(host, TUNNEL)
            if override:
                await host.configure(
                    TUNNEL, {"binary_override": str(root / "tailscale")}, []
                )
            await host.reload(TUNNEL)
            package = host.get(TUNNEL)
            assert not package.broken
            package.instance.validate_config(package.instance.ctx.config)
            result = await host.action(TUNNEL, "check_environment")
            expected = "自定义路径" if override else "系统默认路径中找不到连接程序"
            assert not result["ok"] and expected in result["error"]
            panel = host.public(package)["status_panel"]
            env = next(item for item in panel["checklist"] if item["id"] == "env")
            assert env["status"] == "fail" and expected in env["detail"]
            assert not (await host.action(TUNNEL, START))["ok"]
            assert not package.broken
        finally:
            await host.close()

    asyncio.run(scenario())


def test_cli_probe_uses_host_port_and_binary_override(root, monkeypatch, fake_bin):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            override = str(fake_bin / "tailscale")
            await host.configure(TUNNEL, {"binary_override": override}, [])
            driver = plugin.make_driver(plugin.ctx.config)
            calls = []
            probe = plugin.ctx.services.probe

            async def tracked(binary, args, *, binary_path, timeout):
                calls.append((binary, args, binary_path, timeout))
                return await probe(binary, args, binary_path=binary_path, timeout=timeout)

            monkeypatch.setattr(plugin.ctx.services, "probe", tracked)
            env = await driver.detect_env()
            assert env.ready and env.binary_path == override
            assert calls == [
                ("tailscale", ("--version",), override, 5),
                ("tailscale", ("status", "--json"), override, 5),
            ]
            monkeypatch.setattr(plugin.ctx.services, "allowed", frozenset())
            with pytest.raises(ValueError, match="无权"):
                await driver.probe(plugin.ctx.config, "--version")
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
            endpoint, = plugin.get_remote_endpoints()
            assert (endpoint.url, endpoint.ephemeral) == (expected, settings == QUICK)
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
            assert not plugin.get_remote_endpoints()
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
    ("mode", "local_status", "remote_status", "headers", "sse"),
    [
        ("cloudflare_named", 401, 401, {}, "pass"),
        ("cloudflare_named", 401, 200, {"content-type": "text/event-stream"}, "fail"),
        ("cloudflare_named", 401, 503, {}, "fail"),
        ("cloudflare_named", 502, 401, {}, "fail"),
        ("cloudflare_named", 404, 401, {}, "fail"),
        ("cloudflare_named", 401, 404, {}, "fail"),
        ("cloudflare_named", 401, None, {}, "fail"),
        ("cloudflare_named", 401, 401, {"content-encoding": "gzip"}, "fail"),
        ("cloudflare_named", 401, 401, {"x-accel-buffering": "yes"}, "fail"),
        ("cloudflare_quick", 401, 401, {}, "fail"),
    ],
)
def test_health_checks_without_credentials(
    root, fake_bin, monkeypatch, mode, local_status, remote_status, headers, sse
):
    from backend import app as host_app

    monkeypatch.setattr(host_app, "TOKEN", os.environ["AGENT_TOKEN"])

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

            asgi = httpx.ASGITransport(app=host_app.app)

            async def send(request):
                requests.append(request)
                assert "authorization" not in request.headers
                if request.url.path == "/manifest.webmanifest":
                    return httpx.Response(200, json={"name": "Neko"})
                assert request.headers["accept-encoding"] == "identity"
                if request.url.scheme == "https":
                    if remote_status is None:
                        raise httpx.ReadTimeout("test timeout", request=request)
                    if remote_status != 401 or headers:
                        return httpx.Response(remote_status, headers=headers)
                elif local_status != 401:
                    return httpx.Response(local_status)
                response = await asgi.handle_async_request(request)
                assert response.status_code == 401
                return response

            mock_outbound(monkeypatch, plugin.ctx.http, send, dns={
                "neko.example.com": ["1.1.1.1"],
                "mock-cat-1234.trycloudflare.com": ["1.1.1.1"],
            })
            result = await host.action(TUNNEL, "run_health_check")
            checks = {item["id"]: item["status"] for item in result["data"]["checks"]}
            assert checks == {
                "env": "pass",
                "auth": "pass",
                "local": "pass",
                "https": "pass",
                "auth_boundary": "pass" if remote_status == 401 and not headers.get("content-encoding") else "fail",
                "sse": sse,
            }
            assert result["data"]["overall"] == sse
            assert result["ok"] == (sse == "pass")
            if sse == "pass":
                item = next(
                    item for item in result["data"]["checks"] if item["id"] == "sse"
                )
                assert (
                    "本机和远程均能拦截未登录访问。请登录后试发一条消息，确认回复是否逐字显示。"
                    in item["detail"]
                )
            assert {request.url.scheme for request in requests} == {"http", "https"}
            assert TUNNEL_TOKEN not in json.dumps(result)
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("settings", [NAMED, TAIL], ids=["cloudflare", "tailscale"])
def test_only_tailscale_health_checks_opt_in_to_private_https(root, fake_bin, monkeypatch, settings):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            await host.configure(TUNNEL, settings, [])
            assert (await host.action(TUNNEL, START))["ok"]
            await phase(plugin, "running")
            observed = []

            def send(request):
                assert "authorization" not in request.headers
                observed.append(request.url.scheme)
                if request.url.path == "/manifest.webmanifest":
                    return httpx.Response(200, json={"name": "Neko"})
                return httpx.Response(401)

            mock_outbound(monkeypatch, plugin.ctx.http, send, dns={
                "neko.example.com": ["100.100.30.40"],
                "mock-node.example.ts.net": ["100.100.30.40"],
            })
            result = await plugin.diagnose(True)
            assert result["ok"] == (settings == TAIL)
            assert observed.count("http") == 2
            assert observed.count("https") == (2 if settings == TAIL else 0)
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("content_type", "complete_frame", "status"),
    [
        ("text/event-stream; charset=utf-8", True, "pass"),
        ("text/event-stream", False, "fail"),
        ("text/plain", True, "fail"),
    ],
)
def test_health_checks_local_sse_first_frame_without_token(
    root, fake_bin, monkeypatch, content_type, complete_frame, status
):
    class EventStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if content_type == "text/plain":
                pytest.fail("非 SSE 响应无需读取消息体")
            yield b": hello\r\n\r\ndat"
            yield b'a: {"type":"sync"}\r\n'
            if complete_frame:
                yield b"\r\n"
                pytest.fail("收到首帧后应立即关闭流")

    def send(request):
        assert request.url.host == "127.0.0.1"
        if request.url.path == "/manifest.webmanifest":
            return httpx.Response(200, json={"name": "Neko"})
        return httpx.Response(
            200, headers={"content-type": content_type}, stream=EventStream()
        )

    async def scenario():
        host = await new_host(root, "")
        try:
            plugin = await enable(host, TUNNEL)
            mock_outbound(monkeypatch, plugin.ctx.http, send)
            result = await plugin.diagnose(False)
            checks = {item["id"]: item["status"] for item in result["checks"]}
            assert checks["sse"] == status
            assert checks["auth"] == result["overall"] == "fail"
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
            assert "手动确认" in plugin.state.last_error
            assert "足够强" in (await host.action(TUNNEL, START))["error"]
            assert "access_url" not in plugin.get_status_panel()
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            assert not (fake_bin / "mapping.json").exists()
        finally:
            await host.close()

    asyncio.run(scenario())


def test_watchdog_cleans_up_after_abrupt_host_exit(root, fake_bin):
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


def test_public_tunnel_never_autostarts(root, fake_bin):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            assert plugin.ctx.config["auto_start"] is False
            await host.configure(TUNNEL, QUICK | {"auto_start": True}, [])
            await host.reload(TUNNEL)
            panel = host.public(host.get(TUNNEL))["status_panel"]
            assert panel["phase"] == "error"
            assert "手动确认" in str(panel["alerts"]) and "高危" in str(panel["alerts"])
            assert "口令强度" in panel["summary"]
            assert not (fake_bin / "calls").exists()
        finally:
            await host.close()

    asyncio.run(scenario())


def test_missing_token_and_unknown_host_have_distinct_status(root, monkeypatch):
    async def scenario():
        host = await new_host(root, "")
        try:
            plugin = await enable(host, TUNNEL)
            assert "口令强度：未配置" in plugin.get_status_panel()["summary"]
            monkeypatch.setattr(plugin.ctx, "host_info", None)
            assert "口令强度：未确认" in plugin.get_status_panel()["summary"]

            def forbidden(*args):
                pytest.fail("automatic public start reached preflight")

            monkeypatch.setattr(plugin, "preflight", forbidden)
            await host.configure(TUNNEL, QUICK | {"auto_start": True}, [])
            assert "手动确认" in plugin.state.last_error
        finally:
            await host.close()

    asyncio.run(scenario())
