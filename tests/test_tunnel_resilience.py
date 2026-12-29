"""Regression tests for tunnel v0.3.0 Windows piped I/O, resilience, and gateway sync."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TUNNEL, TUNNEL_TOKEN, enable, new_host

TUNNEL_DIR = Path(__file__).resolve().parents[1] / "plugins" / "neko-plugin-tunnel"


def _load_cloudflare_module():
    if str(TUNNEL_DIR) not in sys.path:
        sys.path.insert(0, str(TUNNEL_DIR))
    spec = importlib.util.spec_from_file_location(
        "neko_tunnel_cf_test", TUNNEL_DIR / "drivers" / "cloudflare.py"
    )
    assert spec and spec.loader
    import drivers.cloudflare as cf

    return cf


class _FakeProcess:
    def __init__(
        self,
        stderr_chunks: list[bytes],
        stdout_chunks: list[bytes] | None = None,
        exit_code: int = 0,
    ):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self._exit_code = exit_code
        self._stopped = asyncio.Event()
        self._stderr_chunks = stderr_chunks
        self._stdout_chunks = stdout_chunks or []
        self.returncode: int | None = None

    def start_feed(self):
        async def _feed(stream, chunks):
            for chunk in chunks:
                stream.feed_data(chunk)
                await asyncio.sleep(0.005)
            stream.feed_eof()

        asyncio.create_task(_feed(self.stderr, self._stderr_chunks))
        asyncio.create_task(_feed(self.stdout, self._stdout_chunks))

    async def wait(self):
        await self._stopped.wait()
        self.returncode = self._exit_code
        return self._exit_code

    async def stop(self):
        self._stopped.set()


def test_cloudflare_piped_mode_parses_quick_url_and_isolates_stdout_stderr_buffers(tmp_path):
    """Interleaved partial chunks on stdout and stderr must never tear or corrupt lines."""
    cf = _load_cloudflare_module()
    states = []
    logs = []

    async def run():
        fake_proc = _FakeProcess(
            stderr_chunks=[
                b"2026-01-01 Quick Tunnel https://win-pipe-",
                b"test.trycloudflare.com\r\n",
                b"2026-01-01 Registered tunnel connection\r\n",
            ],
            stdout_chunks=[
                b"stdout-partial-",
                b"complete-line\r\n",
            ],
        )

        class _FakeServices:
            def resolve_binary(self, binary, *, binary_path=None):
                return binary_path or f"C:\\tools\\{binary}.exe"

            async def spawn(
                self,
                binary,
                args=(),
                *,
                secret_env=None,
                binary_path=None,
                capture_output=False,
            ):
                assert capture_output is True
                assert "--logfile" not in args
                assert "--edge-ip-version" in args and "4" in args
                fake_proc.start_feed()
                return fake_proc

        ctx = SimpleNamespace(
            services=_FakeServices(),
            data_dir=tmp_path,
            spawn_allowed=frozenset({"cloudflared"}),
            config={
                "cloudflare_protocol": "http2",
                "cloudflare_edge_ip_version": "4",
                "acknowledge_quick_ephemeral": True,
                "e2e_probe_interval_sec": 0,
            },
            secrets={},
        )
        driver = cf.CloudflareDriver(ctx, "cloudflare_quick")
        driver.on_state = lambda s: (
            states.append(s),
            asyncio.create_task(fake_proc.stop()) if s.phase == "running" else None,
        )
        driver.on_log = logs.append
        await driver.run_piped(
            "http://127.0.0.1:8000",
            ctx.config,
            0,
            tmp_path,
        )

    asyncio.run(run())
    assert any(
        s.phase == "running" and s.public_url == "https://win-pipe-test.trycloudflare.com"
        for s in states
    )
    assert any(line == "stdout-partial-complete-line" for line in logs)
    assert any("Registered tunnel connection" in line for line in logs)


def test_cloudflare_piped_mode_detects_bad_token(tmp_path):
    cf = _load_cloudflare_module()

    async def run():
        fake_proc = _FakeProcess(
            [b"Provided Tunnel token is not valid\r\n"],
            exit_code=1,
        )

        class _FakeServices:
            async def spawn(
                self,
                binary,
                args=(),
                *,
                secret_env=None,
                binary_path=None,
                capture_output=False,
            ):
                assert secret_env == {"TUNNEL_TOKEN": "cloudflare_tunnel_token"}
                fake_proc.start_feed()
                return fake_proc

        ctx = SimpleNamespace(
            services=_FakeServices(),
            data_dir=tmp_path,
            spawn_allowed=frozenset({"cloudflared"}),
            config={
                "cloudflare_protocol": "auto",
                "cloudflare_public_hostname": "https://neko.example.com",
            },
            secrets={"cloudflare_tunnel_token": TUNNEL_TOKEN},
        )
        driver = cf.CloudflareDriver(ctx, "cloudflare_named")
        driver.on_state = lambda _s: None
        driver.on_log = lambda _l: None

        with pytest.raises(cf.PermanentError, match="Tunnel Token"):
            await driver.run_piped(
                "http://127.0.0.1:8000",
                ctx.config,
                0,
                tmp_path,
            )

    asyncio.run(run())


def test_tunnel_reset_retry_count_does_not_cancel_debounce_and_signs_gateway_with_nonce(root):
    async def check():
        host = await new_host(root)
        try:
            plugin = await enable(host, TUNNEL)
            gateway_requests = []

            class _FakeHttp:
                async def request(self, method, url, *, json=None, headers=None, **_kw):
                    gateway_requests.append((method, url, json, headers))
                    return SimpleNamespace(status_code=200, text='{"ok":true}')

            emitted = []
            plugin.ctx.http = _FakeHttp()
            plugin.ctx.emit_domain_event = lambda event, payload: emitted.append(
                (event, payload)
            )
            plugin.ctx.config = {
                **plugin.ctx.config,
                "mode": "cloudflare_quick",
                "online_debounce_sec": 0.08,
                "origin_gateway_url": "https://neko-gate.example.workers.dev",
            }
            plugin.ctx.secrets = {
                "origin_gateway_secret": "super-secret-gateway-key-1234567890"
            }

            state_cls = type(plugin.state)
            # First transition to running starts debounce task
            plugin.update(
                state_cls(
                    phase="running",
                    mode="cloudflare_quick",
                    public_url="https://abc123.trycloudflare.com",
                    ephemeral=True,
                    restart_count=2,
                )
            )
            first_task = plugin._debounce_task
            assert first_task is not None and not first_task.done()

            # Simulating reset_retry_count() updating restart_count=0 on the same running URL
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
            assert not first_task.cancelled()

            await asyncio.sleep(0.15)
            assert len(gateway_requests) == 1
            method, url, body, headers = gateway_requests[0]
            assert method == "PUT"
            assert url == "https://neko-gate.example.workers.dev/_gate/origin"
            ts = headers["X-Neko-Timestamp"]
            nonce = headers["X-Neko-Nonce"]
            assert len(nonce) == 32
            assert body["nonce"] == nonce
            expected_sig = hmac.new(
                b"super-secret-gateway-key-1234567890",
                f"{ts}.{nonce}.https://abc123.trycloudflare.com".encode(),
                hashlib.sha256,
            ).hexdigest()
            assert headers["X-Neko-Signature"] == expected_sig
            assert len(emitted) == 1
            assert emitted[0][0] == "tunnel.online"
            assert emitted[0][1]["stable_url"] == "https://neko-gate.example.workers.dev"
            assert emitted[0][1]["ephemeral"] is False
            assert plugin.effective_access_url() == (
                "https://neko-gate.example.workers.dev",
                False,
            )
        finally:
            await host.close()

    asyncio.run(check())


def test_probe_public_health_treats_access_redirects_as_healthy_and_5xx_as_dead(tmp_path):
    cf = _load_cloudflare_module()

    class _FakeStreamResp:
        def __init__(self, code: int):
            self.status_code = code

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    class _FakeHttp:
        def __init__(self, code: int):
            self.code = code

        def stream(self, *_a, **_kw):
            return _FakeStreamResp(self.code)

    async def check():
        for healthy_code in (200, 302, 401, 403):
            driver = cf.CloudflareDriver(SimpleNamespace(http=_FakeHttp(healthy_code)), "cloudflare_named")
            ok, _ = await driver.probe_public_health("https://neko.example.com")
            assert ok is True, healthy_code
        for dead_code in (502, 503, 504, 530):
            driver = cf.CloudflareDriver(SimpleNamespace(http=_FakeHttp(dead_code)), "cloudflare_named")
            ok, _ = await driver.probe_public_health("https://neko.example.com")
            assert ok is False, dead_code

    asyncio.run(check())


def test_cloudflare_tailed_file_fallback_when_host_spawn_lacks_capture_output(tmp_path):
    cf = _load_cloudflare_module()
    states = []

    async def run():
        stopped = asyncio.Event()

        class _LegacyProc:
            async def wait(self):
                await stopped.wait()
                return 0

            async def stop(self):
                stopped.set()

        class _LegacyServices:
            async def spawn(self, binary, args=(), *, secret_env=None, binary_path=None):
                assert "--logfile" in args
                log_file = Path(args[args.index("--logfile") + 1])

                async def _write():
                    await asyncio.sleep(0.02)
                    log_file.write_text(
                        "2026-01-01 Quick Tunnel https://tail-fallback.trycloudflare.com\n"
                        "2026-01-01 Registered tunnel connection\n",
                        encoding="utf-8",
                    )

                asyncio.create_task(_write())
                return _LegacyProc()

        ctx = SimpleNamespace(
            services=_LegacyServices(),
            data_dir=tmp_path,
            spawn_allowed=frozenset({"cloudflared"}),
            config={
                "cloudflare_protocol": "auto",
                "acknowledge_quick_ephemeral": True,
                "e2e_probe_interval_sec": 0,
            },
            secrets={},
        )
        driver = cf.CloudflareDriver(ctx, "cloudflare_quick")
        assert driver._supports_capture_output() is False
        driver.on_state = lambda s: (
            states.append(s),
            stopped.set() if s.phase == "running" else None,
        )
        driver.on_log = lambda _l: None
        await driver.run_tailed_file("http://127.0.0.1:8000", ctx.config, 0, tmp_path)

    asyncio.run(run())
    assert any(
        s.phase == "running" and s.public_url == "https://tail-fallback.trycloudflare.com"
        for s in states
    )
