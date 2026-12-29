"""Regression tests for tunnel v0.3.0 health probing, finite retry budgets, and gateway sync."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

from conftest import TUNNEL, enable, new_host

from neko_plugin_sdk import PluginHttpError, PluginHttpLimitError

TUNNEL_DIR = Path(__file__).resolve().parents[1] / "plugins" / "neko-plugin-tunnel"


def _load_drivers():
    if str(TUNNEL_DIR) not in sys.path:
        sys.path.insert(0, str(TUNNEL_DIR))
    spec = importlib.util.spec_from_file_location(
        "neko_tunnel_cf_test", TUNNEL_DIR / "drivers" / "cloudflare.py"
    )
    assert spec and spec.loader
    import drivers as drv_pkg
    import drivers.cloudflare as cf

    return drv_pkg, cf


class _FakeStreamResp:
    def __init__(self, status_code: int, *, json_body=None, headers=None, json_error=False):
        self.status_code = status_code
        self.headers = headers or {}
        self._json_body = json_body
        self._json_error = json_error

    async def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._json_body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


class _RoutingHttp:
    def __init__(self, handler):
        self._handler = handler

    def stream(self, method, url, **kwargs):
        res = self._handler(method, url, kwargs)
        if isinstance(res, Exception):
            raise res
        return res


def test_default_probe_preserves_finite_retry_limit_and_quick_url_cap(monkeypatch):
    """P1-4 regression: default 30s/2-fail probe must NOT reset retry budget at 60s when unhealthy."""
    drv_pkg, cf = _load_drivers()
    clock = {"mono": 1000.0, "wall": 1700000000.0}
    orig_sleep = asyncio.sleep

    async def fake_sleep(dt: float):
        clock["mono"] += dt
        clock["wall"] += dt
        await orig_sleep(0)

    monkeypatch.setattr(drv_pkg.time, "monotonic", lambda: clock["mono"])
    monkeypatch.setattr(drv_pkg.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(drv_pkg.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(drv_pkg, "local_outbound_ipv4", lambda: "192.168.1.10")

    def http_handler(_method, url, _kw):
        if url.startswith("http://127.0.0.1:"):
            return _FakeStreamResp(200, json_body={"status": "ok", "draining_for_restart": False})
        # Public tunnel perpetually fails with 530 (Cloudflare 1033)
        return _FakeStreamResp(530)

    class _SimCloudflareDriver(cf.CloudflareDriver):
        def __init__(self, ctx, mode_id):
            super().__init__(ctx, mode_id)
            self.created_urls: list[str] = []

        async def run_once(self, local_url, config, count):
            url = f"https://quick-{len(self.created_urls) + 1}.trycloudflare.com"
            self.created_urls.append(url)
            self.update("running", count=count, url=url)
            reason = await self.watch_liveness(local_url, url, config, is_private=False)
            if reason:
                raise TimeoutError(reason)

    states = []

    async def run():
        ctx = SimpleNamespace(http=_RoutingHttp(http_handler))
        driver = _SimCloudflareDriver(ctx, "cloudflare_quick")
        driver.on_state = states.append
        driver.on_log = lambda _l: None
        await driver.supervise(
            "http://127.0.0.1:8000",
            {
                "max_restart_attempts": 1,
                "e2e_probe_interval_sec": 30,
                "e2e_probe_fail_threshold": 2,
            },
        )
        return driver

    driver = asyncio.run(run())
    reconnect_counts = [s.restart_count for s in states if s.phase == "reconnecting"]
    assert reconnect_counts == [1], reconnect_counts
    assert states[-1].phase == "degraded"
    assert states[-1].restart_count == 1
    assert len(driver.created_urls) == 2


def test_confirmed_healthy_uptime_resets_retry_budget(monkeypatch):
    """Retry budget resets only after verified Neko /api/health responses stay healthy for >=60s."""
    drv_pkg, cf = _load_drivers()
    clock = {"mono": 5000.0, "wall": 1700000000.0}
    orig_sleep = asyncio.sleep

    async def fake_sleep(dt: float):
        clock["mono"] += dt
        clock["wall"] += dt
        await orig_sleep(0)

    monkeypatch.setattr(drv_pkg.time, "monotonic", lambda: clock["mono"])
    monkeypatch.setattr(drv_pkg.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(drv_pkg.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(drv_pkg, "local_outbound_ipv4", lambda: "192.168.1.10")

    probe_calls = {"remote": 0}

    def http_handler(_method, url, _kw):
        if url.startswith("http://127.0.0.1:"):
            return _FakeStreamResp(200, json_body={"status": "ok"})
        probe_calls["remote"] += 1
        # 3 healthy probes (t=30, 60, 90 -> 60s since first confirmation at t=30), then connector fails
        if probe_calls["remote"] <= 3:
            return _FakeStreamResp(200, json_body={"status": "ok"})
        return _FakeStreamResp(502)

    states = []

    async def run():
        ctx = SimpleNamespace(http=_RoutingHttp(http_handler))
        driver = cf.CloudflareDriver(ctx, "cloudflare_named")
        driver.on_state = states.append
        driver.on_log = lambda _l: None
        driver.update("running", count=1, url="https://neko.example.com")
        reason = await driver.watch_liveness(
            "http://127.0.0.1:8000",
            "https://neko.example.com",
            {"e2e_probe_interval_sec": 30, "e2e_probe_fail_threshold": 2},
        )
        assert "连续 2 次失败" in reason
        return driver

    driver = asyncio.run(run())
    # Must have called reset_retry_count() once confirmed healthy for >=60s
    assert any(s.phase == "running" and s.restart_count == 0 for s in states)
    # After the later failure, confirmed state was cleared again
    assert driver._budget_reset_ready is False


def test_probe_classifies_neko_access_wrong_origin_draining_and_local_faults(monkeypatch):
    """P1-4 & P2-1: distinguish verified Neko health, Access redirects, wrong origins, host draining, and local faults."""
    drv_pkg, cf = _load_drivers()

    async def check_public(resp):
        driver = cf.CloudflareDriver(SimpleNamespace(http=_RoutingHttp(lambda *_: resp)), "cloudflare_named")
        return await driver.probe_public_health("https://neko.example.com")

    async def run():
        # Verified Neko JSON
        assert (await check_public(_FakeStreamResp(200, json_body={"status": "ok"}))).kind == "healthy"
        # Wrong site returning HTML 200 or unrelated JSON must NOT be treated as healthy
        assert (await check_public(_FakeStreamResp(200, json_error=True))).kind == "wrong_origin"
        assert (await check_public(_FakeStreamResp(200, json_body={"hello": "world"}))).kind == "wrong_origin"
        # Cloudflare Access redirect & Access challenge headers classified separately
        assert (
            await check_public(
                _FakeStreamResp(
                    302,
                    headers={"Location": "https://org.cloudflareaccess.com/cdn-cgi/access/login"},
                )
            )
        ).kind == "access_protected"
        assert (
            await check_public(
                _FakeStreamResp(403, headers={"cf-mitigated": "challenge"})
            )
        ).kind == "access_protected"
        # Remote Neko draining returns 503 {"status": "draining"}
        assert (
            await check_public(_FakeStreamResp(503, json_body={"status": "draining"}))
        ).kind == "host_draining"
        # Generic 502/530 -> connector_failed; response-limit error -> local_fault
        assert (await check_public(_FakeStreamResp(530))).kind == "connector_failed"
        assert (await check_public(PluginHttpLimitError("too large"))).kind == "local_fault"

        # Now verify watch_liveness skips rebuilds on Access, host draining, and local faults
        clock = {"mono": 100.0, "wall": 1700000000.0}
        orig_sleep = asyncio.sleep

        async def fake_sleep(dt: float):
            clock["mono"] += dt
            clock["wall"] += dt
            await orig_sleep(0)

        monkeypatch.setattr(drv_pkg.time, "monotonic", lambda: clock["mono"])
        monkeypatch.setattr(drv_pkg.time, "time", lambda: clock["wall"])
        monkeypatch.setattr(drv_pkg.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(drv_pkg, "local_outbound_ipv4", lambda: "192.168.1.10")

        step = {"n": 0}

        def scripted_http(_method, url, _kw):
            if url.startswith("http://127.0.0.1:"):
                # Step 2: local host draining; Step 3: local host unreachable; Step 4+: healthy
                if step["n"] == 2:
                    return _FakeStreamResp(200, json_body={"status": "ok", "draining_for_restart": True})
                if step["n"] == 3:
                    return PluginHttpError("connection refused")
                return _FakeStreamResp(200, json_body={"status": "ok"})
            step["n"] += 1
            if step["n"] == 1:
                return _FakeStreamResp(
                    302,
                    headers={"Location": "https://org.cloudflareaccess.com/login"},
                )
            return _FakeStreamResp(502)

        seen_states = []
        driver = cf.CloudflareDriver(SimpleNamespace(http=_RoutingHttp(scripted_http)), "cloudflare_named")
        driver.on_state = seen_states.append
        driver.on_log = lambda _l: None
        driver.update("running", count=0, url="https://neko.example.com")
        reason = await driver.watch_liveness(
            "http://127.0.0.1:8000",
            "https://neko.example.com",
            {"e2e_probe_interval_sec": 30, "e2e_probe_fail_threshold": 2},
        )
        assert "连续 2 次失败" in reason
        # Step 1 (Access), Step 2 (local draining), Step 3 (local fault) did NOT count;
        # only Steps 4 and 5 triggered the threshold=2 rebuild!
        assert step["n"] == 5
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

