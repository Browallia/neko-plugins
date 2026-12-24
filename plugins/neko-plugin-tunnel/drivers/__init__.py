"""Asynchronous tunnel drivers using the host service supervisor."""

import asyncio
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, Protocol
from urllib.parse import urlsplit

TunnelPhase = Literal[
    "stopped", "starting", "running", "reconnecting", "degraded", "error"
]
TOKEN_FIELD = "cloudflare_tunnel_token"
PROBE_TIMEOUT = 5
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
        if not self.ctx.services or self.binary_name not in self.ctx.spawn_allowed:
            raise ValueError("宿主未授权启动此服务")
        override = config.get("binary_override") or None
        try:
            return self.ctx.services.resolve_binary(
                self.binary_name, binary_path=override
            )
        except ValueError as exc:
            if override:
                raise ValueError(f"无效的自定义路径：{exc}") from None
            return ""

    def validate_config(self, config, secrets):
        if not self.binary_path(config):
            raise ValueError(f"宿主 PATH 中未找到 CLI。{self.install_hint}")

    async def spawn(self, config, args, **kwargs):
        return await self.ctx.services.spawn(
            self.binary_name,
            args,
            binary_path=config.get("binary_override") or None,
            **kwargs,
        )

    async def probe(self, config, *args):
        return await self.ctx.services.probe(
            self.binary_name,
            args,
            binary_path=config.get("binary_override") or None,
            timeout=PROBE_TIMEOUT,
        )

    async def detect_env(self):
        config = self.ctx.config
        try:
            binary = self.binary_path(config)
        except ValueError as exc:
            return EnvCheckResult(False, detail=str(exc))
        if not binary:
            return EnvCheckResult(
                False, install_hint=self.install_hint, detail="宿主 PATH 中未找到 CLI"
            )
        try:
            output = await self.probe(config, "--version")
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
