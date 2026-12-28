"""Cross-platform unit tests for CloudflareDriver piped log streaming (Windows fallback)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TUNNEL_TOKEN

TUNNEL_DIR = Path(__file__).resolve().parents[1] / "plugins" / "neko-plugin-tunnel"


def _load_cloudflare_module():
    if str(TUNNEL_DIR) not in sys.path:
        sys.path.insert(0, str(TUNNEL_DIR))
    spec = importlib.util.spec_from_file_location(
        "neko_tunnel_cf_test", TUNNEL_DIR / "drivers" / "cloudflare.py"
    )
    assert spec and spec.loader
    # Ensure drivers package is importable relative to TUNNEL_DIR
    import drivers.cloudflare as cf

    return cf


class _FakeProcess:
    def __init__(self, lines: list[bytes], exit_code: int = 0):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self._exit_code = exit_code
        self._stopped = asyncio.Event()
        self._lines = lines
        self.returncode: int | None = None

    def start_feed(self):
        async def _feed():
            for line in self._lines:
                self.stderr.feed_data(line)
                await asyncio.sleep(0.01)
            self.stderr.feed_eof()
            self.stdout.feed_eof()

        asyncio.create_task(_feed())

    async def wait(self):
        await self._stopped.wait()
        self.returncode = self._exit_code
        return self._exit_code

    async def stop(self):
        self._stopped.set()


def test_cloudflare_piped_mode_parses_quick_url_and_redacts(tmp_path):
    cf = _load_cloudflare_module()
    states = []
    logs = []

    async def run():
        fake_proc = _FakeProcess(
            [
                b"2026-01-01 Quick Tunnel https://win-pipe-test.trycloudflare.com\r\n",
                b"2026-01-01 Registered tunnel connection\r\n",
            ]
        )

        class _FakeServices:
            def resolve_binary(self, binary, *, binary_path=None):
                return binary_path or f"C:\\tools\\{binary}.exe"

            async def spawn(self, binary, args=(), *, secret_env=None, binary_path=None, capture_output=False):
                assert capture_output is True
                assert "--logfile" not in args
                fake_proc.start_feed()
                return fake_proc

        ctx = SimpleNamespace(
            services=_FakeServices(),
            data_dir=tmp_path,
            spawn_allowed=frozenset({"cloudflared"}),
            config={"cloudflare_protocol": "auto", "acknowledge_quick_ephemeral": True},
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
            {"cloudflare_protocol": "auto", "acknowledge_quick_ephemeral": True},
            0,
            tmp_path,
        )

    asyncio.run(run())
    assert any(s.phase == "running" and s.public_url == "https://win-pipe-test.trycloudflare.com" for s in states)
    assert any("Registered tunnel connection" in line for line in logs)


def test_cloudflare_piped_mode_detects_bad_token(tmp_path):
    cf = _load_cloudflare_module()

    async def run():
        fake_proc = _FakeProcess(
            [b"Provided Tunnel token is not valid\r\n"],
            exit_code=1,
        )

        class _FakeServices:
            async def spawn(self, binary, args=(), *, secret_env=None, binary_path=None, capture_output=False):
                assert secret_env == {"TUNNEL_TOKEN": "cloudflare_tunnel_token"}
                fake_proc.start_feed()
                return fake_proc

        ctx = SimpleNamespace(
            services=_FakeServices(),
            data_dir=tmp_path,
            spawn_allowed=frozenset({"cloudflared"}),
            config={"cloudflare_protocol": "auto", "cloudflare_public_hostname": "https://neko.example.com"},
            secrets={"cloudflare_tunnel_token": TUNNEL_TOKEN},
        )
        driver = cf.CloudflareDriver(ctx, "cloudflare_named")
        driver.on_state = lambda _s: None
        driver.on_log = lambda _l: None

        with pytest.raises(cf.PermanentError, match="Tunnel Token"):
            await driver.run_piped(
                "http://127.0.0.1:8000",
                {"cloudflare_protocol": "auto", "cloudflare_public_hostname": "https://neko.example.com"},
                0,
                tmp_path,
            )

    asyncio.run(run())
