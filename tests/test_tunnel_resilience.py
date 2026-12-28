"""Tests for Layer 2-4 tunnel resilience: infinite backoff, E2E liveness probe, debounce, and gateway sync."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
from conftest import enable, mock_outbound, new_host

from backend.core import storage

TUNNEL_DIR = Path(__file__).resolve().parents[1] / "plugins" / "neko-plugin-tunnel"


def _load_tunnel_modules():
    if str(TUNNEL_DIR) not in sys.path:
        sys.path.insert(0, str(TUNNEL_DIR))
    drivers_mod = importlib.import_module("drivers")
    cf_mod = importlib.import_module("drivers.cloudflare")
    return drivers_mod, cf_mod


def test_cloudflare_command_includes_edge_ip_version(tmp_path):
    _, cf = _load_tunnel_modules()
    ctx = SimpleNamespace(services=None, data_dir=tmp_path, spawn_allowed=frozenset(), config={}, secrets={})
    driver = cf.CloudflareDriver(ctx, "cloudflare_quick")
    args_v4, env_v4 = driver.command(
        "http://127.0.0.1:8000",
        {"cloudflare_protocol": "http2", "cloudflare_edge_ip_version": "4"},
        tmp_path,
        use_logfile=False,
    )
    assert env_v4 is None
    assert "--protocol" in args_v4 and "http2" in args_v4
    assert "--edge-ip-version" in args_v4 and "4" in args_v4
    assert args_v4[-2:] == ["--url", "http://127.0.0.1:8000"]

    args_auto, _ = driver.command(
        "http://127.0.0.1:8000",
        {"cloudflare_protocol": "auto", "cloudflare_edge_ip_version": "auto"},
        tmp_path,
        use_logfile=False,
    )
    assert "--edge-ip-version" not in args_auto


def test_infinite_backoff_when_max_restart_attempts_zero(monkeypatch):
    drivers_mod, _ = _load_tunnel_modules()
    delays: list[float] = []
    phases: list[str] = []
    attempts = 0

    class _FlakyDriver(drivers_mod.SupervisedDriver):
        binary_name = "cloudflared"
        exposes_public_internet = True
        _backoff_cap_sec = 60.0

        async def run_once(self, local_url, config, count):
            nonlocal attempts
            attempts += 1
            if attempts >= 8:
                raise asyncio.CancelledError
            raise OSError("network down")

    async def fake_sleep(sec):
        delays.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def scenario():
        ctx = SimpleNamespace(services=None, data_dir=None, spawn_allowed=frozenset(), config={}, secrets={})
        driver = _FlakyDriver(ctx, "cloudflare_named")
        driver.on_state = lambda s: phases.append(s.phase)
        driver.on_log = lambda _line: None
        try:
            await driver.supervise("http://127.0.0.1:8000", {"max_restart_attempts": 0})
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert "degraded" not in phases
    assert delays == [2, 4, 8, 16, 32, 60, 60]


def test_e2e_liveness_probe_triggers_rebuild_after_consecutive_failures(monkeypatch):
    drivers_mod, _ = _load_tunnel_modules()
    probe_results = iter([(True, "ok"), (False, "HTTP 530"), (False, "HTTP 530")])
    logs: list[str] = []

    class _ProbeDriver(drivers_mod.SupervisedDriver):
        binary_name = "cloudflared"
        exposes_public_internet = True
        _probe_tick_sec = 0.01

        async def probe_public_health(self, url, *, is_private=False, timeout=8.0):
            return next(probe_results)

    async def scenario():
        ctx = SimpleNamespace(http=object(), services=None, data_dir=None, spawn_allowed=frozenset(), config={}, secrets={})
        driver = _ProbeDriver(ctx, "cloudflare_named")
        driver.on_log = logs.append
        reason = await asyncio.wait_for(
            driver.watch_liveness(
                "https://neko.example.com",
                {"e2e_probe_interval_sec": 0.02, "e2e_probe_fail_threshold": 2},
            ),
            timeout=2.0,
        )
        assert "连续 2 次失败" in reason
        assert any("1/2" in line for line in logs)
        assert any("2/2" in line for line in logs)

    asyncio.run(scenario())


def test_debounce_gateway_sync_and_notify_prefers_stable_url(root, monkeypatch):
    drivers_mod, _ = _load_tunnel_modules()
    gateway_requests: list[tuple[str, dict, bytes]] = []
    emitted: list[tuple[str, dict]] = []

    def gw_handler(request: httpx.Request) -> httpx.Response:
        gateway_requests.append((str(request.url), dict(request.headers), request.content))
        return httpx.Response(200, json={"ok": True})

    async def scenario():
        host = await new_host(root)
        storage.set_settings({"delivery_quiet_enabled": "false"})
        try:
            tunnel = await enable(host, "neko-plugin-tunnel", "local")
            mock_outbound(monkeypatch, tunnel.ctx.http, gw_handler, dns={
                "neko-gate.example.workers.dev": ["1.1.1.1"],
            })
            await host.configure(
                "neko-plugin-tunnel",
                {
                    "mode": "cloudflare_quick",
                    "acknowledge_quick_ephemeral": True,
                    "origin_gateway_url": "https://neko-gate.example.workers.dev",
                    "origin_gateway_secret": "super-secret-hmac-key-123456",
                    "online_debounce_sec": 0,
                },
                [],
            )
            monkeypatch.setattr(
                tunnel.ctx,
                "emit_domain_event",
                lambda name, data: emitted.append((name, data)) or True,
            )

            # Simulate quick tunnel coming online
            tunnel.update(
                drivers_mod.TunnelState(
                    "running",
                    "cloudflare_quick",
                    public_url="https://ephemeral-1.trycloudflare.com",
                    ephemeral=True,
                )
            )
            assert tunnel._debounce_task is not None
            await tunnel._debounce_task

            # Verify HMAC-SHA256 signed PUT /_gate/origin
            assert len(gateway_requests) == 1
            url, headers, body = gateway_requests[0]
            assert url == "https://neko-gate.example.workers.dev/_gate/origin"
            payload = json.loads(body.decode("utf-8"))
            assert payload["origin"] == "https://ephemeral-1.trycloudflare.com"
            ts = headers["x-neko-timestamp"]
            expected_sig = hmac.new(
                b"super-secret-hmac-key-123456",
                f"{ts}.https://ephemeral-1.trycloudflare.com".encode(),
                hashlib.sha256,
            ).hexdigest()
            assert headers["x-neko-signature"] == expected_sig

            # Effective access endpoint & domain event expose stable URL (not ephemeral)
            (ep,) = tunnel.get_remote_endpoints()
            assert ep.url == "https://neko-gate.example.workers.dev"
            assert ep.ephemeral is False
            assert len(emitted) == 1
            ev_name, ev_data = emitted[0]
            assert ev_name == "tunnel.online"
            assert ev_data["stable_url"] == "https://neko-gate.example.workers.dev"
            assert ev_data["ephemeral"] is False

            # Verify neko-plugin-notify prefers stable_url for click target
            notify = await enable(host, "neko-plugin-notify", "local")
            notify_captured: list[bytes] = []
            mock_outbound(
                monkeypatch,
                notify.ctx.http,
                lambda req: (notify_captured.append(req.content), httpx.Response(200, json={"ok": True}))[1],
                dns={"ntfy.sh": ["1.1.1.1"]},
            )
            await host.configure(
                "neko-plugin-notify",
                {
                    "enabled_channels": ["ntfy"],
                    "ntfy_server_url": "https://ntfy.sh",
                    "ntfy_topic": "neko-stable-test",
                    "quiet_hours_enabled": False,
                },
                [],
            )
            res = await notify.on_event(ev_name, ev_data)
            assert res is not None and res.ok is True
            ntfy_body = json.loads(notify_captured[0].decode("utf-8"))
            assert ntfy_body["click"] == "https://neko-gate.example.workers.dev"
            assert "固定入口" in ntfy_body["message"]
        finally:
            await host.close()

    asyncio.run(scenario())
