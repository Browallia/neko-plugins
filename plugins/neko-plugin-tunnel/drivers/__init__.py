"""Asynchronous tunnel drivers for the Neko PA 0.6.0 service supervisor."""

import asyncio
import os
import re
import shutil
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlsplit

from backend.runtime.adapters.process import cli_env

TunnelPhase = Literal[
    "stopped", "starting", "running", "reconnecting", "degraded", "error"
]
TOKEN_FIELD = "cloudflare_tunnel_token"
DNS_NAME = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
    re.I,
)
HTTPS_ORIGIN = re.compile(r"https://([a-z0-9.-]+)(?::([0-9]{1,5}))?", re.I)


def https_origin(value: str) -> str:
    match = HTTPS_ORIGIN.fullmatch(value)
    if not match or not DNS_NAME.fullmatch(match[1]):
        raise ValueError("访问地址须为无路径、参数或凭证的 HTTPS 域名")
    host, port = match.groups()
    if host.rsplit(".", 1)[1].isdigit() or (port and not 0 < int(port) <= 65535):
        raise ValueError("访问域名或端口无效")
    parsed = urlsplit(value)
    return f"https://{parsed.hostname}" + (
        f":{parsed.port}" if parsed.port not in (None, 443) else ""
    )


@dataclass(frozen=True)
class EnvCheckResult:
    installed: bool
    binary_path: str = ""
    version: str = ""
    logged_in: bool | None = None
    ready: bool = False
    install_hint: str = ""
    detail: str = ""
    dns_name: str = ""


@dataclass(frozen=True)
class TunnelState:
    phase: TunnelPhase
    mode: str
    public_url: str = ""
    ephemeral: bool = False
    started_at: float | None = None
    restart_count: int = 0
    last_error: str = ""


class TunnelDriver(Protocol):
    mode_id: str
    binary_name: str
    exposes_public_internet: bool

    async def detect_env(self) -> EnvCheckResult: ...
    def validate_config(self, config: Mapping, secrets: Mapping[str, str]) -> None: ...
    async def start(
        self,
        local_url: str,
        config: Mapping,
        secrets: Mapping[str, str],
        on_state: Callable[[TunnelState], None],
        on_log: Callable[[str], None],
    ) -> None: ...
    async def stop(self) -> None: ...
    def current_state(self) -> TunnelState: ...


class PermanentError(ValueError):
    """A failure that requires an operator to change the configuration."""


class SupervisedDriver:
    ephemeral = False

    def __init__(self, ctx, mode_id):
        self.ctx = ctx
        self.mode_id = mode_id
        self.state = TunnelState("stopped", mode_id, ephemeral=self.ephemeral)
        self.task = None

    def current_state(self):
        return self.state

    def binary_path(self, config):
        env = cli_env()
        executable = shutil.which(self.binary_name, path=env.get("PATH"))
        override = config.get("binary_override")
        if override:
            path = Path(override)
            if (
                not path.is_absolute()
                or path.name != self.binary_name
                or path.resolve() != path
                or not path.is_file()
                or not os.access(path, os.X_OK)
                or not executable
                or Path(os.path.abspath(executable)) != path
            ):
                raise ValueError(
                    "自定义路径须与宿主 PATH 找到的同名可执行文件一致，且路径不得包含符号链接"
                )
        return os.path.abspath(executable) if executable else ""

    def validate_config(self, config, secrets):
        self.binary_path(config)

    async def probe(self, binary, *args):
        # The host supervisor owns long-lived processes. This path runs bounded,
        # read-only CLI probes whose stdout the supervisor does not expose.
        env = {
            key: value
            for key, value in cli_env().items()
            if not key.lower().endswith("_proxy")
        }
        process = await asyncio.create_subprocess_exec(
            binary,
            *args,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(5):
                try:
                    await process.stdout.readexactly(256 * 1024 + 1)
                except asyncio.IncompleteReadError as exc:
                    if await process.wait() == 0:
                        return exc.partial.decode(errors="replace")
                raise ValueError("CLI 探测失败或响应过大")
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                # Drain the remaining pipe so wait can finish after an oversized reply.
                await process.communicate()

    async def detect_env(self):
        try:
            binary = self.binary_path(self.ctx.config)
        except ValueError as exc:
            return EnvCheckResult(False, detail=str(exc))
        if not binary:
            return EnvCheckResult(
                False, install_hint=self.install_hint, detail="宿主 PATH 中未找到 CLI"
            )
        try:
            output = await self.probe(binary, "--version")
        except (OSError, ValueError, TimeoutError):
            return EnvCheckResult(True, binary, detail="无法读取 CLI 版本")
        match = re.search(r"(?<![\d.])(\d+)\.(\d+)\.(\d+)", output)
        version = match[0] if match else ""
        ready = bool(match and tuple(map(int, match.groups())) >= self.minimum_version)
        minimum = ".".join(map(str, self.minimum_version))
        return EnvCheckResult(
            True,
            binary,
            version,
            ready=ready,
            detail=f"{self.binary_name} {version}"
            if ready
            else f"请升级 {self.binary_name} 至 {minimum} 或更新版本",
        )

    def update(self, phase, *, count=0, url="", error=""):
        self.state = TunnelState(
            phase,
            self.mode_id,
            url,
            self.ephemeral,
            time.monotonic() if phase == "running" else None,
            count,
            error,
        )
        self.on_state(self.state)

    async def start(self, local_url, config, secrets, on_state, on_log):
        self.validate_config(config, secrets)
        self.on_state = on_state
        self.on_log = on_log
        self.update("starting")
        self.task = asyncio.create_task(self.supervise(local_url, config))

    async def supervise(self, local_url, config):
        count = 0
        while True:
            try:
                await self.run_once(local_url, config, count)
                error = "隧道进程已退出"
            except PermanentError as exc:
                self.update("error", count=count, error=str(exc))
                return
            except (OSError, ValueError, TimeoutError):
                error = "隧道进程启动失败、提前退出或等待就绪超时"
            if self.state.started_at and time.monotonic() - self.state.started_at >= 60:
                count = 0
            if count >= config["max_restart_attempts"]:
                self.update("degraded", count=count, error=error)
                return
            delay = min(2 * 2**count, 30)
            count += 1
            self.update("reconnecting", count=count, error=error)
            await asyncio.sleep(delay)
            self.update("starting", count=count)

    async def stop(self):
        if self.task:
            if not self.task.done():
                self.task.cancel()
            finishing = asyncio.gather(self.task, return_exceptions=True)
            try:
                await asyncio.shield(finishing)
            except asyncio.CancelledError:
                await finishing
                raise
            finally:
                self.task = None

    def reset_retry_count(self):
        if self.state.restart_count:
            self.state = replace(self.state, restart_count=0)
            self.on_state(self.state)
