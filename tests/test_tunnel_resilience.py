"""Regression tests for tunnel v0.3.0 health probing, finite retry budgets, and gateway sync."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import TUNNEL, enable, mock_outbound, new_host

from backend.plugins.outbound_http import PluginHttpClient
from neko_plugin_sdk import PluginHttpPermissionError

TUNNEL_DIR = Path(__file__).resolve().parents[1] / "plugins" / "neko-plugin-tunnel"
LOCAL = "http://127.0.0.1:8000"
PUBLIC = "https://neko.example.com"
ERROR_PAGE = b"<!doctype html><title>Cloudflare error</title>".ljust(7500)


@pytest.fixture
def probe_clock(monkeypatch):
    monkeypatch.syspath_prepend(str(TUNNEL_DIR))
    import drivers

    now = 1000.0
    orig_sleep = asyncio.sleep

    async def fake_sleep(dt: float):
        nonlocal now
        now += dt
        await orig_sleep(0)

    monkeypatch.setattr(drivers, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    monkeypatch.setattr(drivers.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(drivers, "local_outbound_ipv4", lambda: "192.168.1.10")


@asynccontextmanager
async def _probe_driver(monkeypatch, send):
    """Mock only the transport so the host enforces Content-Length and read limits."""
    monkeypatch.syspath_prepend(str(TUNNEL_DIR))
    from drivers.cloudflare import CloudflareDriver

    http = PluginHttpClient({"network:loopback", "network:outbound:*"})
    mock_outbound(monkeypatch, http, send, dns={
        "neko.example.com": ["1.1.1.1"],
        "quick-1.trycloudflare.com": ["1.1.1.1"],
        "quick-2.trycloudflare.com": ["1.1.1.1"],
    })
    driver = CloudflareDriver(SimpleNamespace(http=http), "cloudflare_quick")
    driver.on_log = lambda _line: None
    try:
        yield driver
    finally:
        await driver.stop()
        await http.aclose()


@pytest.mark.parametrize(
    ("session_two", "reset"),
    [
        pytest.param([], False, id="persistent-failure"),
        pytest.param([200, 200], False, id="30s-confirmed"),
        pytest.param([200, 403, 200, 503, 200, 404, 200, 502, 200], False, id="interrupted"),
        pytest.param([200] * 3, True, id="60s-confirmed"),
        pytest.param([200] * 6, True, id="150s-confirmed"),
        pytest.param([200] * 3 + [404, 502, 200], True, id="dip-after-reset"),
    ],
)
def test_supervise_consumes_only_earned_retry_resets(monkeypatch, probe_clock, session_two, reset):
    statuses = iter([530, 530, *session_two, 502, 502])
    launches = []
    states = []

    def send(request):
        if request.url.scheme == "http":
            return httpx.Response(200, json={"status": "ok"})
        status = next(statuses, None)
        assert status is not None, "The supervisor failed to act on two consecutive 5xx responses"
        if status == 200:
            return httpx.Response(200, json={"status": "ok"})
        if status == 503:
            return httpx.Response(503, json={"status": "draining"})
        if status == 403:
            return httpx.Response(403, headers={"cf-mitigated": "challenge"})
        return httpx.Response(status, content=ERROR_PAGE)

    async def run():
        async with _probe_driver(monkeypatch, send) as driver:
            third_running = asyncio.get_running_loop().create_future()

            async def run_once(local_url, config, count):
                launches.append(count)
                url = f"https://quick-{len(launches)}.trycloudflare.com"
                driver.update("running", count=count, url=url)
                if len(launches) == 3:
                    third_running.set_result(None)
                    await asyncio.Future()
                reason = await driver.watch_liveness(local_url, url, config)
                assert "连续 2 次失败" in reason
                assert ("HTTP 530" if len(launches) == 1 else "HTTP 502") in reason
                raise TimeoutError(reason)

            driver.run_once = run_once
            driver.on_state = states.append
            driver.task = asyncio.create_task(driver.supervise(LOCAL, {"max_restart_attempts": 1}))
            done, _ = await asyncio.wait(
                {driver.task, third_running}, timeout=2, return_when=asyncio.FIRST_COMPLETED
            )
            assert done
            if driver.task in done:
                driver.task.result()

    asyncio.run(run())
    assert launches == ([0, 1, 1] if reset else [0, 1])
    assert [s.restart_count for s in states if s.phase == "reconnecting"] == launches[1:]
    second = [s.restart_count for s in states if s.public_url == "https://quick-2.trycloudflare.com"]
    assert second[0] == 1 and second[-1] == (0 if reset else 1)
    assert states[-1].phase == ("running" if reset else "degraded")
    assert states[-1].restart_count == 1


def test_public_probe_handles_large_error_pages_and_bounds_health_json(monkeypatch):
    async def check(status, **kwargs):
        async with _probe_driver(monkeypatch, lambda _: httpx.Response(status, **kwargs)) as driver:
            return await driver.probe_public_health(PUBLIC)

    async def large_html():
        yield ERROR_PAGE
        pytest.fail("Should not keep reading a response larger than the JSON limit")

    async def run():
        for status in (500, 502, 504, 520, 530):
            outcome = await check(status, content=ERROR_PAGE)
            assert outcome.kind == "connector_failed"
            assert outcome.detail == f"HTTP {status}"
        oversized = await check(530, content=ERROR_PAGE.ljust(65537))
        assert oversized.kind == "connector_failed"
        assert oversized.detail == "PluginHttpLimitError"
        challenge = await check(403, headers={"cf-mitigated": "challenge"})
        assert challenge.kind == "access_protected"
        assert (await check(200, json={"status": "ok"})).kind == "healthy"
        assert (await check(503, json={"status": "draining"})).kind == "host_draining"
        assert (await check(200, json={"hello": "world"})).kind == "wrong_origin"
        assert (await check(200, content=b"<html>")).kind == "wrong_origin"
        assert (await check(503, content=b"<html>")).kind == "connector_failed"
        for status, expected in ((200, "wrong_origin"), (503, "connector_failed")):
            assert (await check(status, content=large_html())).kind == expected
            assert (await check(status, content=b"[" * 2000)).kind == expected
            body = b'{"status":"draining"}'.ljust(4097)
            assert (await check(status, content=body)).kind == expected

    asyncio.run(run())


def test_probe_skips_access_draining_and_local_faults(monkeypatch, probe_clock):
    step = 0

    def send(request):
        nonlocal step
        if request.url.scheme == "http":
            if step == 2:
                return httpx.Response(200, json={"status": "ok", "draining_for_restart": True})
            if step == 3:
                raise httpx.ConnectError("connection refused")
            return httpx.Response(200, json={"status": "ok"})
        step += 1
        if step == 1:
            return httpx.Response(302, headers={"Location": "https://org.cloudflareaccess.com/login"})
        if step == 4:
            raise PluginHttpPermissionError("Outbound HTTP target is not authorized")
        return httpx.Response(502)

    async def run():
        seen_states = []
        async with _probe_driver(monkeypatch, send) as driver:
            driver.on_state = seen_states.append
            driver.update("running", url=PUBLIC)
            assert (await driver.probe_public_health(PUBLIC, timeout=0)).kind == "local_fault"
            reason = await driver.watch_liveness(LOCAL, PUBLIC, {})
            assert "连续 2 次失败" in reason
            assert step == 6
            assert any("Cloudflare Access" in s.probe_notice for s in seen_states)

    asyncio.run(run())


def test_tunnel_gateway_retries_in_session_and_resyncs_on_secret_change(root):
    """P2-2: decouple event dedup from gateway sync, retry boundedly in-session, and react to secret updates."""

    async def check():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            plugin._gateway_retry_delays = (0.02, 0.02)
            gateway_requests = []
            outcomes = [503, 200, 200]

            class _FakeHttp:
                async def request(self, method, url, *, json=None, headers=None, **_kw):
                    gateway_requests.append((method, url, json, headers))
                    code = outcomes.pop(0) if outcomes else 200
                    return SimpleNamespace(status_code=code, text='{"ok":true}')

            emitted = []
            plugin.ctx.http = _FakeHttp()
            plugin.ctx.emit_domain_event = lambda event, payload: emitted.append(
                (event, payload)
            )
            plugin.ctx.config = {
                **plugin.ctx.config,
                "mode": "cloudflare_quick",
                "online_debounce_sec": 0.03,
                "origin_gateway_url": "https://neko-gate.example.workers.dev",
            }
            secret_v1 = "super-secret-gateway-key-1234567890"
            plugin.ctx.secrets = {"origin_gateway_secret": secret_v1}
            plugin.gateway_secret_digest = plugin._secret_digest("origin_gateway_secret")

            state_cls = type(plugin.state)
            plugin.update(
                state_cls(
                    phase="running",
                    mode="cloudflare_quick",
                    public_url="https://abc123.trycloudflare.com",
                    ephemeral=True,
                    restart_count=1,
                    probe_notice="Cloudflare Access 提示",
                )
            )
            assert any("Cloudflare Access" in a["text"] for a in plugin.alerts())

            first_task = plugin._debounce_task
            assert first_task is not None and not first_task.done()
            # Simulating reset_retry_count() on same running URL must not cancel debounce
            plugin.update(
                state_cls(
                    phase="running",
                    mode="cloudflare_quick",
                    public_url="https://abc123.trycloudflare.com",
                    ephemeral=True,
                    restart_count=0,
                )
            )
            assert plugin._debounce_task is first_task

            await asyncio.sleep(0.15)
            # Attempt 1 failed (503) -> emitted raw URL fallback; Attempt 2 succeeded (200) -> emitted stable_url!
            assert len(gateway_requests) == 2
            seq1 = gateway_requests[0][2]["seq"]
            seq2 = gateway_requests[1][2]["seq"]
            assert seq2 > seq1
            _, url2, body2, hdrs2 = gateway_requests[1]
            assert url2 == "https://neko-gate.example.workers.dev/_gate/origin"
            expected_sig = hmac.new(
                secret_v1.encode(),
                f"{hdrs2['X-Neko-Timestamp']}.{hdrs2['X-Neko-Seq']}.{hdrs2['X-Neko-Nonce']}.https://abc123.trycloudflare.com".encode(),
                hashlib.sha256,
            ).hexdigest()
            assert hdrs2["X-Neko-Signature"] == expected_sig
            assert body2["seq"] == int(hdrs2["X-Neko-Seq"])
            assert len(emitted) == 2
            assert "stable_url" not in emitted[0][1]
            assert emitted[1][1]["stable_url"] == "https://neko-gate.example.workers.dev"
            assert plugin.effective_access_url() == (
                "https://neko-gate.example.workers.dev",
                False,
            )

            # Rotating origin_gateway_secret triggers live resync WITHOUT stopping the running tunnel
            secret_v2 = "rotated-secret-gateway-key-9876543210"
            old_cfg = dict(plugin.ctx.config)
            plugin.ctx.secrets = {"origin_gateway_secret": secret_v2}
            await plugin.on_config_changed(old_cfg, dict(old_cfg))
            await asyncio.sleep(0.08)
            assert plugin.state.phase == "running"
            assert len(gateway_requests) == 3
            _, _, body3, hdrs3 = gateway_requests[2]
            assert body3["seq"] > seq2
            expected_sig_v2 = hmac.new(
                secret_v2.encode(),
                f"{hdrs3['X-Neko-Timestamp']}.{hdrs3['X-Neko-Seq']}.{hdrs3['X-Neko-Nonce']}.https://abc123.trycloudflare.com".encode(),
                hashlib.sha256,
            ).hexdigest()
            assert hdrs3["X-Neko-Signature"] == expected_sig_v2
        finally:
            await host.close()

    asyncio.run(check())
