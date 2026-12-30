"""Regression tests for tunnel health probing, finite retry budgets, and gateway sync."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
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
QUICK = "https://quick-1.trycloudflare.com"
GATEWAY = "https://gw.example.com"
GATEWAY_SECRET = "test-gateway-secret-123456789"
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
        large_page = ERROR_PAGE.ljust(100 * 1024)
        assert (await check(530, content=large_page)).detail == "HTTP 530"
        assert (await check(200, content=large_page)).kind == "wrong_origin"
        for status in (401, 403):
            assert (await check(status, content=large_page)).kind == "access_protected"
        challenge = await check(200, headers={"cf-mitigated": "challenge"})
        assert challenge.kind == "access_protected"
        for status in (200, 403, 530):
            outcome = await check(status, headers={"Content-Length": str(256 * 1024 + 1)})
            assert outcome.kind == "probe_unreadable"
        encoded = await check(200, headers={"Content-Encoding": "gzip"})
        assert encoded.kind == "probe_unreadable"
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


@pytest.mark.parametrize(
    ("gap", "notice"),
    [
        ("permission", ""),
        ("local", ""),
        ("access", "Cloudflare Access"),
        ("oversized", "大小或编码"),
    ],
)
def test_only_consecutive_confirmed_failures_rebuild(monkeypatch, probe_clock, gap, notice):
    step = 0
    checked_local = []

    def send(request):
        nonlocal step
        if request.url.scheme == "http":
            checked_local.append(step)
            if step == 2 and gap == "local":
                raise httpx.ConnectError("connection refused")
            return httpx.Response(200, json={"status": "ok"})
        step += 1
        assert step <= 4
        if step == 2:
            if gap == "permission":
                raise PluginHttpPermissionError("Outbound HTTP target is not authorized")
            if gap == "access":
                return httpx.Response(403, content=ERROR_PAGE.ljust(100 * 1024))
            if gap == "oversized":
                return httpx.Response(200, content=ERROR_PAGE.ljust(256 * 1024 + 1))
        return httpx.Response(502, content=ERROR_PAGE)

    async def run():
        states = []
        async with _probe_driver(monkeypatch, send) as driver:
            driver.on_state = states.append
            driver.update("running", url=PUBLIC)
            reason = await driver.watch_liveness(LOCAL, PUBLIC, {})
            assert "连续 2 次失败" in reason and step == 4
            assert checked_local == ([1, 2, 3, 4] if gap == "local" else [1, 3, 4])
            if notice:
                assert any(notice in state.probe_notice for state in states)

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


def _receipt(body, *, status=200):
    return httpx.Response(status, json={"ok": True, "origin": body["origin"], "seq": body["seq"]})


async def _wait_for_gateway(plugin):
    for name in ("_debounce_task", "_gateway_sync_task"):
        task = getattr(plugin, name)
        if task is not None:
            await asyncio.wait_for(task, timeout=2)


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
                    return _receipt(json, status=code)

            emitted = []
            plugin.ctx.http = _FakeHttp()
            plugin.ctx.emit_domain_event = lambda event, payload: emitted.append((event, payload)) or True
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

            await _wait_for_gateway(plugin)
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
            await _wait_for_gateway(plugin)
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


@pytest.mark.parametrize("server_seq", [0, 1_800_000_000_000])
def test_gateway_reserves_order_before_send_and_resyncs_after_restart(root, monkeypatch, server_seq):
    async def run():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            ctx = plugin.ctx
            ctx.secrets = {"origin_gateway_secret": GATEWAY_SECRET}
            clock = 1_800_000_000
            monkeypatch.setattr(time, "time", lambda: clock)
            state_file = ctx.data_dir / "gateway_sync_state.json"
            sent = []

            def send(request):
                body = json.loads(request.content)
                ts, seq = body["ts"], body["seq"]
                assert request.headers["X-Neko-Timestamp"] == str(ts)
                assert request.headers["X-Neko-Seq"] == str(seq)
                signature = hmac.new(
                    GATEWAY_SECRET.encode(),
                    f"{ts}.{seq}.{body['nonce']}.{body['origin']}".encode(),
                    hashlib.sha256,
                ).hexdigest()
                assert request.headers["X-Neko-Signature"] == signature
                saved = state_file.read_text(encoding="utf-8")
                assert request.url.host not in saved and GATEWAY_SECRET not in saved
                key = hashlib.sha256(f"https://{request.url.host}".encode()).hexdigest()
                assert json.loads(saved)[key]["last_seq"] == seq
                assert "confirmed_ts" in json.loads(saved)[key]
                sent.append((ts, seq, body["nonce"]))
                if len(sent) == 2:
                    return httpx.Response(409, json={
                        "error": "stale_update", "last_ts": 1_800_000_015, "last_seq": server_seq,
                    })
                return _receipt(body)

            mock_outbound(monkeypatch, ctx.http, send, dns={
                "gw.example.com": ["1.1.1.1"], "other.example.com": ["1.1.1.1"],
            })

            async def restart_and_sync(gateway):
                ctx.config = {**ctx.config, "mode": "cloudflare_quick", "origin_gateway_url": gateway}
                fresh = type(plugin)(ctx)
                fresh._gateway_retry_delays = (0, 0)
                fresh.state = type(fresh.state)("running", "cloudflare_quick", QUICK, True)
                assert await fresh.sync_origin_gateway(QUICK)

            await restart_and_sync("https://GW.example.com:443")
            clock -= 60
            await restart_and_sync(GATEWAY)
            await restart_and_sync("https://other.example.com")
            await restart_and_sync(GATEWAY)
            resumed_seq = max(2, server_seq) + 1
            assert [(ts, seq) for ts, seq, _ in sent] == [
                (1_800_000_000, 1),
                (1_800_000_000, 2),
                (1_800_000_015, resumed_seq),
                (clock, 1),
                (1_800_000_015, resumed_seq + 1),
            ]
            assert len({nonce for _, _, nonce in sent}) == len(sent)
        finally:
            await host.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "conflict",
    [
        {"last_ts": -1, "last_seq": 90},
        {"last_ts": True, "last_seq": 90},
        {"last_ts": 2**63, "last_seq": 90},
        {"last_ts": 0, "last_seq": "90"},
        {"last_ts": 0, "last_seq": 2**53},
        {"last_ts": 0, "last_seq": 90},
    ],
)
def test_gateway_conflicts_are_bounded_and_ignore_invalid_cursors(root, monkeypatch, conflict):
    async def run():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            plugin.ctx.config = {**plugin.ctx.config, "origin_gateway_url": GATEWAY}
            plugin.ctx.secrets = {"origin_gateway_secret": GATEWAY_SECRET}
            plugin.state = type(plugin.state)("running", "cloudflare_quick", QUICK, True)
            plugin._gateway_retry_delays = (0, 0, 0)
            sent = []

            def send(request):
                sent.append(json.loads(request.content)["seq"])
                return httpx.Response(409, json={"error": "stale_update", **conflict})

            mock_outbound(monkeypatch, plugin.ctx.http, send, dns={"gw.example.com": ["1.1.1.1"]})
            assert not await plugin.sync_origin_gateway(QUICK)
            if conflict == {"last_ts": 0, "last_seq": 90}:
                assert sent == [1, 91]
            else:
                assert 1 <= len(sent) <= 4 and sent == list(range(1, len(sent) + 1))
        finally:
            await host.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["remove_url", "remove_secret", "change_url", "change_secret"])
def test_gateway_change_publishes_raw_fallback_once(root, monkeypatch, change):
    async def run():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            plugin._gateway_retry_delays = (0, 0)
            emitted = []
            requests = []

            def send(request):
                requests.append(request.url.host)
                if len(requests) == 1:
                    return _receipt(json.loads(request.content))
                assert len(emitted) == 1, "A config change must exhaust retries before fallback"
                return httpx.Response(503)

            mock_outbound(monkeypatch, plugin.ctx.http, send, dns={
                "gw.example.com": ["1.1.1.1"], "new.example.com": ["1.1.1.1"],
            })
            plugin.ctx.emit_domain_event = lambda event, payload: emitted.append((event, payload)) or True
            plugin.ctx.config = {
                **plugin.ctx.config, "mode": "cloudflare_quick",
                "origin_gateway_url": GATEWAY, "online_debounce_sec": 0,
            }
            plugin.ctx.secrets = {"origin_gateway_secret": GATEWAY_SECRET}
            plugin.gateway_secret_digest = plugin._secret_digest("origin_gateway_secret")
            plugin.update(type(plugin.state)("running", "cloudflare_quick", QUICK, True))
            await _wait_for_gateway(plugin)
            assert emitted[0][1]["stable_url"] == GATEWAY

            old = plugin.ctx.config
            if change.endswith("url"):
                gateway = "" if change == "remove_url" else "https://new.example.com"
                plugin.ctx.config = {**old, "origin_gateway_url": gateway}
            else:
                secret = "" if change == "remove_secret" else GATEWAY_SECRET + "-rotated"
                plugin.ctx.secrets = {"origin_gateway_secret": secret}
            await plugin.on_config_changed(old, plugin.ctx.config)
            await _wait_for_gateway(plugin)
            assert len(requests) == (1 if change.startswith("remove") else 4)
            assert plugin.get_status_panel()["access_url"]["url"] == QUICK
            assert emitted[1:] == [
                ("tunnel.online", {"public_url": QUICK, "mode": "cloudflare_quick", "ephemeral": True})
            ]

            old = plugin.ctx.config
            plugin.ctx.config = {**old, "origin_gateway_url": ""}
            plugin.ctx.secrets = {}
            await plugin.on_config_changed(old, plugin.ctx.config)
            await _wait_for_gateway(plugin)
            assert len(emitted) == 2
        finally:
            await host.close()

    asyncio.run(run())


def test_tunnel_redacts_secrets_before_truncation_and_drains_tasks_on_unload(root):
    async def run():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            plugin.ctx.secrets = {"origin_gateway_secret": GATEWAY_SECRET}
            # Secret spanning the 512-char truncation boundary must be redacted BEFORE truncation.
            secret_prefix = "sk-proj-1234567890abcdefghij"
            padded = ("x" * 499) + " " + secret_prefix + "KLMNOPQRST"
            plugin.add_log(padded)
            assert secret_prefix[:12] not in plugin.logs[-1]
            assert "[已脱敏]" in plugin.logs[-1]
            assert GATEWAY_SECRET not in plugin._sanitize_text(f"err {GATEWAY_SECRET}")

            # In-flight gateway sync task must be fully finished when on_unload() returns.
            started = asyncio.Event()
            cleaned = asyncio.Event()

            class _SlowHttp:
                async def request(self, *_args, **_kwargs):
                    started.set()
                    try:
                        await asyncio.sleep(60)
                    finally:
                        cleaned.set()

            plugin.ctx.http = _SlowHttp()
            plugin.ctx.config = {
                **plugin.ctx.config,
                "mode": "cloudflare_quick",
                "origin_gateway_url": GATEWAY,
                "online_debounce_sec": 0,
            }
            plugin.update(type(plugin.state)("running", "cloudflare_quick", QUICK, True))
            await asyncio.wait_for(started.wait(), timeout=2)
            task = plugin._gateway_sync_task
            assert task is not None and not task.done()
            await plugin.on_unload()
            assert task.done() and cleaned.is_set()
        finally:
            await host.close()

    asyncio.run(run())



@pytest.mark.parametrize("invalid", ["empty", "html", "origin", "seq", "boolean", "accepted", "ok"])
def test_gateway_requires_matching_worker_receipt(root, monkeypatch, invalid):
    async def run():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            _configure_gateway(plugin)
            plugin._gateway_retry_delays = ()
            plugin._event_retry_delays = ()
            emitted = []
            plugin.ctx.emit_domain_event = lambda event, payload: emitted.append(payload) or True

            def send(request):
                payload = json.loads(request.content)
                receipt = {"ok": True, "origin": QUICK, "seq": payload["seq"]}
                if invalid == "empty":
                    return httpx.Response(200)
                if invalid == "html":
                    return httpx.Response(200, text="<html>sign in</html>")
                if invalid in ("seq", "boolean"):
                    receipt["seq"] = payload["seq"] - 1 if invalid == "seq" else True
                if invalid == "origin":
                    receipt["origin"] = "https://old.trycloudflare.com"
                if invalid == "ok":
                    receipt["ok"] = 1
                return httpx.Response(202 if invalid == "accepted" else 200, json=receipt)

            mock_outbound(monkeypatch, plugin.ctx.http, send, dns={"gw.example.com": ["1.1.1.1"]})
            plugin.update(type(plugin.state)("running", "cloudflare_quick", QUICK, True))
            await _wait_for_gateway(plugin)
            assert plugin.effective_access_url() == (QUICK, True)
            assert plugin.get_status_panel()["access_url"] == {
                "label": "远程访问地址", "url": QUICK, "show_qr": True, "ephemeral": True,
            }
            assert len(emitted) == 1 and "stable_url" not in emitted[0]
        finally:
            await host.close()

    asyncio.run(run())


def _configure_gateway(plugin):
    plugin.ctx.config = {
        **plugin.ctx.config, "mode": "cloudflare_quick",
        "origin_gateway_url": GATEWAY, "online_debounce_sec": 0,
    }
    plugin.ctx.secrets = {"origin_gateway_secret": GATEWAY_SECRET}
    plugin.gateway_secret_digest = plugin._secret_digest("origin_gateway_secret")


@pytest.mark.parametrize("legacy_state", [False, True])
def test_rejected_future_timestamp_does_not_survive_clock_correction(root, monkeypatch, legacy_state):
    async def run():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            _configure_gateway(plugin)
            plugin.state = type(plugin.state)("running", "cloudflare_quick", QUICK, True)
            plugin._gateway_retry_delays = ()
            server_now = 1_800_000_000
            clock = server_now + 86400
            monkeypatch.setattr(time, "time", lambda: clock)
            sent = []

            def send(request):
                body = json.loads(request.content)
                sent.append((body["ts"], body["seq"]))
                if abs(body["ts"] - server_now) > 300:
                    return httpx.Response(401)
                return _receipt(body)

            mock_outbound(monkeypatch, plugin.ctx.http, send, dns={"gw.example.com": ["1.1.1.1"]})
            assert not await plugin.sync_origin_gateway(QUICK)
            if legacy_state:
                key = hashlib.sha256(GATEWAY.encode()).hexdigest()
                (plugin.ctx.data_dir / "gateway_sync_state.json").write_text(
                    json.dumps({key: {"last_ts": clock, "last_seq": 1}}), encoding="utf-8",
                )
            clock = server_now
            restarted = type(plugin)(plugin.ctx)
            restarted.state = plugin.state
            assert await restarted.sync_origin_gateway(QUICK)
            assert sent == [(server_now + 86400, 1), (server_now, 2)]
        finally:
            await host.close()

    asyncio.run(run())


@pytest.mark.parametrize("subscriber_recovers", [True, False])
def test_online_notification_only_deduplicates_after_delivery(root, subscriber_recovers):
    async def run():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            plugin.ctx.config = {**plugin.ctx.config, "online_debounce_sec": 0}
            plugin._event_retry_delays = (0, 0)
            attempts = []
            received = []

            def emit(event, payload):
                attempts.append(event)
                if subscriber_recovers and len(attempts) > 1:
                    received.append(payload)
                    return True
                return False

            plugin.ctx.emit_domain_event = emit
            state = type(plugin.state)("running", "cloudflare_quick", QUICK, True)
            plugin.update(state)
            assert plugin._last_emitted_event == ("", "")
            task = plugin._event_retry_task
            assert task is not None
            plugin.update(state)
            assert plugin._event_retry_task is task
            await task
            for _ in range(5):
                plugin.update(state)
            assert attempts == ["tunnel.online"] * (2 if subscriber_recovers else 3)
            assert len(received) == int(subscriber_recovers)
            assert plugin._last_emitted_event == ((QUICK, "") if subscriber_recovers else ("", ""))
            if not subscriber_recovers:
                plugin._event_retry_delays = (60,)
                plugin.update(plugin.stopped_state())
                plugin.update(state)
                pending = plugin._event_retry_task
                await plugin.on_unload()
                assert pending.cancelled()
        finally:
            await host.close()

    asyncio.run(run())


@pytest.mark.parametrize("broken_host", ["gw.example.com", "quick-1.trycloudflare.com"])
def test_diagnostics_check_qr_destination_and_quick_separately(root, monkeypatch, broken_host):
    async def run():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            _configure_gateway(plugin)
            state = type(plugin.state)("running", "cloudflare_quick", QUICK, True)
            plugin.state = state
            requests = []

            def send(request):
                if request.method == "PUT":
                    return _receipt(json.loads(request.content))
                requests.append(request.url.host)
                if request.url.host == broken_host:
                    return httpx.Response(502)
                if request.url.path == "/manifest.webmanifest":
                    return httpx.Response(200, json={"name": "Neko"})
                return httpx.Response(401)

            async def detect_env():
                return SimpleNamespace(ready=True, installed=True, detail="Cloudflared detected")

            driver = SimpleNamespace(detect_env=detect_env, exposes_public_internet=True)
            monkeypatch.setattr(plugin, "make_driver", lambda config: driver)
            mock_outbound(monkeypatch, plugin.ctx.http, send, dns={
                "gw.example.com": ["1.1.1.1"], "quick-1.trycloudflare.com": ["1.1.1.1"],
            })
            assert await plugin.sync_origin_gateway(QUICK)
            result = await plugin.diagnose(True)
            panel = plugin.get_status_panel()
            assert panel["access_url"]["url"] == GATEWAY
            assert requests.count("gw.example.com") == requests.count("quick-1.trycloudflare.com") == 2
            checks = {item["id"]: item for item in panel["checklist"]}
            assert result["overall"] == "fail"
            assert checks["https"]["status"] == ("pass" if broken_host == "gw.example.com" else "fail")
            assert checks["gateway_https"]["status"] == ("fail" if broken_host == "gw.example.com" else "pass")
            assert "临时隧道" in checks["https"]["label"] and "固定网关" in checks["gateway_https"]["label"]
            old = plugin.ctx.config
            plugin.ctx.config = {**old, "origin_gateway_url": ""}
            await plugin.on_config_changed(old, plugin.ctx.config)
            assert plugin.checks == []
            assert plugin.effective_access_url() == (QUICK, True)
        finally:
            await host.close()

    asyncio.run(run())
