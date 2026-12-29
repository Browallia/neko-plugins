"""Asynchronous tunnel drivers using the host service supervisor."""

import asyncio
import re
import socket
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import Literal, Protocol
from urllib.parse import urlsplit

from neko_plugin_sdk import (
    PluginHttpError,
    PluginHttpLimitError,
    PluginHttpPermissionError,
)

TunnelPhase = Literal[
    "stopped", "starting", "running", "reconnecting", "degraded", "error"
]
ProbeKind = Literal[
    "healthy",
    "host_draining",
    "access_protected",
    "wrong_origin",
    "probe_unreadable",
    "local_fault",
    "connector_failed",
]
TOKEN_FIELD = "cloudflare_tunnel_token"
PROBE_TIMEOUT = 5
PUBLIC_RESPONSE_LIMIT = 256 * 1024
HEALTH_JSON_LIMIT = 4096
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
class ProbeOutcome:
    kind: ProbeKind
    detail: str = ""


@dataclass(frozen=True)
class TunnelState:
    phase: TunnelPhase
    mode: str
    public_url: str = ""
    ephemeral: bool = False
    started_at: float | None = None
    restart_count: int = 0
    last_error: str = ""
    probe_notice: str = ""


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


def local_outbound_ipv4(target: str = "198.41.192.1", port: int = 443) -> str:
    """Best-effort local IPv4 route probe (sends zero packets) to detect NIC/VPN switches."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((target, port))
        return sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()


class PermanentError(ValueError):
    """A failure that requires an operator to change the configuration."""


class SupervisedDriver:
    ephemeral = False
    _probe_tick_sec = 5.0
    _resume_jump_sec = 15.0
    _backoff_cap_sec = 60.0
    _healthy_reset_sec = 60.0

    def __init__(self, ctx, mode_id):
        self.ctx = ctx
        self.mode_id = mode_id
        self.state = TunnelState("stopped", mode_id, ephemeral=self.ephemeral)
        self.task = None
        self._e2e_probe_active = False
        self._budget_reset_ready = False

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
            raise ValueError(f"系统默认路径中找不到连接程序。{self.install_hint}")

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
                False, install_hint=self.install_hint, detail="系统默认路径中找不到连接程序"
            )
        try:
            output = await self.probe(config, "--version")
        except (OSError, ValueError, TimeoutError):
            return EnvCheckResult(True, binary, detail="无法读取连接程序的版本")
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

    def set_probe_notice(self, notice: str) -> None:
        if self.state.probe_notice != notice:
            if notice:
                with suppress(Exception):
                    self.on_log(notice)
            self.state = replace(self.state, probe_notice=notice)
            self.on_state(self.state)

    @staticmethod
    def _is_access_response(status: int, headers: Mapping[str, str]) -> bool:
        if status in (401, 403):
            return True
        lower = {str(k).lower(): str(v) for k, v in headers.items()}
        if 300 <= status < 400:
            with suppress(ValueError):
                loc_host = (urlsplit(lower.get("location", "")).hostname or "").lower()
                if loc_host.endswith(".cloudflareaccess.com") or loc_host == "cloudflareaccess.com":
                    return True
        return (
            any(k.startswith("cf-access") for k in lower)
            or bool(lower.get("cf-mitigated"))
            or "cloudflareaccess" in lower.get("www-authenticate", "").lower()
        )

    async def probe_local_health(
        self, local_url: str, *, timeout: float = 3.0
    ) -> ProbeOutcome:
        """Check local Neko /api/health to distinguish host draining or local faults from connector errors."""
        http = getattr(self.ctx, "http", None)
        if http is None or not local_url:
            return ProbeOutcome("healthy", "skip")
        try:
            async with http.stream(
                "GET",
                f"{local_url.rstrip('/')}/api/health",
                timeout=timeout,
                max_response_bytes=8192,
                allow_loopback=True,
            ) as response:
                status = response.status_code
                try:
                    body = await response.json()
                except ValueError:
                    body = None
                if isinstance(body, dict) and (
                    body.get("status") == "draining"
                    or body.get("draining_for_restart") is True
                ):
                    return ProbeOutcome("host_draining", f"本机宿主排空中（HTTP {status}）")
                if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
                    return ProbeOutcome("healthy", "ok")
                return ProbeOutcome("local_fault", f"本机健康接口异常（HTTP {status}）")
        except (PluginHttpError, PluginHttpLimitError, OSError, TimeoutError, ValueError) as exc:
            return ProbeOutcome("local_fault", f"本机健康检查失败（{exc.__class__.__name__}）")

    async def probe_public_health(
        self, url: str, *, is_private: bool = False, timeout: float = 8.0
    ) -> ProbeOutcome:
        """Active anonymous E2E probe against <public_url>/api/health with structured payload validation."""
        http = getattr(self.ctx, "http", None)
        if http is None or not url:
            return ProbeOutcome("healthy", "skip")
        # Timeout is the only caller-controlled SDK limit. Redirects stay disabled.
        if type(timeout) not in (int, float) or not 0 < timeout <= 600:
            return ProbeOutcome("local_fault", "公网探活超时设置无效")
        try:
            async with http.stream(
                "GET",
                f"{url.rstrip('/')}/api/health",
                timeout=timeout,
                # The host checks Content-Length before exposing even a 5xx status.
                max_response_bytes=PUBLIC_RESPONSE_LIMIT,
                follow_redirects=False,
                allow_private=is_private,
            ) as response:
                status = response.status_code
                if status >= 500 and status != 503:
                    return ProbeOutcome("connector_failed", f"HTTP {status}")
                headers = getattr(response, "headers", None) or {}
                if self._is_access_response(status, headers):
                    return ProbeOutcome("access_protected", f"HTTP {status}")
                if status not in (200, 503):
                    return ProbeOutcome("wrong_origin", f"HTTP {status}")
                try:
                    body = await response.json(max_bytes=HEALTH_JSON_LIMIT)
                except (PluginHttpLimitError, ValueError, RecursionError):
                    body = None
                if isinstance(body, dict) and body.get("status") == "draining":
                    return ProbeOutcome("host_draining", "宿主正在排空")
                if status == 503:
                    return ProbeOutcome("connector_failed", "HTTP 503")
                if isinstance(body, dict) and body.get("status") == "ok":
                    return ProbeOutcome("healthy", "ok")
                return ProbeOutcome(
                    "wrong_origin",
                    "HTTP 200 响应不符合 Neko /api/health 结构",
                )
        except (PluginHttpPermissionError, ValueError) as exc:
            return ProbeOutcome("local_fault", exc.__class__.__name__)
        except (PluginHttpError, OSError, TimeoutError) as exc:
            # The host rejects large lengths and unsupported encodings before yielding status.
            if isinstance(exc, PluginHttpLimitError) or (
                isinstance(exc, PluginHttpError)
                and str(exc) == "Unsupported outbound HTTP content encoding"
            ):
                return ProbeOutcome("probe_unreadable", "响应大小或编码超出宿主限制")
            return ProbeOutcome("connector_failed", exc.__class__.__name__)

    async def watch_liveness(
        self,
        local_url: str,
        url: str,
        config: Mapping,
        *,
        is_private: bool = False,
    ) -> str:
        """Continuously detect connector failures, OS sleep/resume jumps, and NIC switches.

        Only confirms health (and unlocks retry-budget reset) on verified Neko JSON responses.
        Separately reports Cloudflare Access interception and skips rebuilds during host draining
        or local probe faults.
        """
        interval = float(config.get("e2e_probe_interval_sec", 30))
        if interval <= 0 or getattr(self.ctx, "http", None) is None or not url:
            await asyncio.Future()
            return ""
        self._e2e_probe_active = True
        threshold = max(1, int(config.get("e2e_probe_fail_threshold", 2)))
        failures = 0
        healthy_since = None
        last_wall = time.time()
        last_mono = time.monotonic()
        last_ip = local_outbound_ipv4()
        next_probe_at = last_mono + interval

        while True:
            now_mono = time.monotonic()
            sleep_for = min(self._probe_tick_sec, max(0.05, next_probe_at - now_mono))
            await asyncio.sleep(sleep_for)

            now_wall = time.time()
            now_mono = time.monotonic()
            drift = abs((now_wall - last_wall) - (now_mono - last_mono))
            current_ip = local_outbound_ipv4()
            fast_reason = ""
            if drift >= self._resume_jump_sec:
                fast_reason = f"检测到系统休眠唤醒（时间跳变 {int(drift)}s），立即核验公网链路"
            elif last_ip and current_ip and current_ip != last_ip:
                fast_reason = f"检测到出口网卡变化（{last_ip} -> {current_ip}），立即核验公网链路"
            last_wall = now_wall
            last_mono = now_mono
            if current_ip:
                last_ip = current_ip

            if not fast_reason and now_mono < next_probe_at:
                continue
            if fast_reason:
                with suppress(Exception):
                    self.on_log(fast_reason)

            outcome = await self.probe_public_health(url, is_private=is_private)
            probe_done_mono = time.monotonic()
            next_probe_at = probe_done_mono + interval

            if outcome.kind != "connector_failed":
                failures = 0
            if outcome.kind == "healthy":
                self.set_probe_notice("")
                if healthy_since is None:
                    healthy_since = probe_done_mono
                if probe_done_mono - healthy_since >= self._healthy_reset_sec:
                    self.reset_retry_count()
                continue

            # A gap breaks the streak, not a reset already earned by this session.
            healthy_since = None
            if outcome.kind == "host_draining":
                with suppress(Exception):
                    self.on_log("宿主正在排空或重启，暂停公网探活重建")
                continue

            if outcome.kind == "access_protected":
                self.set_probe_notice(
                    f"匿名探活被访问控制拦截（{outcome.detail}），"
                    "请检查 Cloudflare Access 等访问策略，已跳过自动重建。"
                )
                continue

            if outcome.kind == "wrong_origin":
                self.set_probe_notice(
                    f"公网地址返回了非 Neko 响应（{outcome.detail}），"
                    "请检查域名绑定与隧道路由配置。"
                )
                continue

            if outcome.kind == "probe_unreadable":
                self.set_probe_notice(
                    f"公网探活无法读取响应（{outcome.detail}），无法判断隧道状态，已跳过自动重建。"
                )
                continue

            if outcome.kind == "local_fault":
                with suppress(Exception):
                    self.on_log(f"本机探活异常（{outcome.detail}），暂不判定为隧道连接器失效")
                continue

            # Remote connector failure: check local Neko before counting against connector budget.
            local_outcome = await self.probe_local_health(local_url)
            if local_outcome.kind == "host_draining":
                failures = 0
                with suppress(Exception):
                    self.on_log("检测到本机宿主正在排空重启，暂不重建隧道")
                continue
            if local_outcome.kind != "healthy":
                failures = 0
                with suppress(Exception):
                    self.on_log(
                        f"本机 Neko 不可达或响应异常（{local_outcome.detail}），暂不判定为隧道连接器失效"
                    )
                continue

            failures += 1
            with suppress(Exception):
                self.on_log(
                    f"公网端到端探活失败（{failures}/{threshold}，{outcome.detail}）"
                )
            if failures >= threshold:
                return f"公网端到端探活连续 {failures} 次失败（{outcome.detail}），触发自动重建"

    async def supervise(self, local_url, config):
        count = 0
        while True:
            self._e2e_probe_active = False
            self._budget_reset_ready = False
            try:
                await self.run_once(local_url, config, count)
                error = "隧道进程已退出"
            except PermanentError as exc:
                self.update("error", count=self.state.restart_count, error=str(exc))
                return
            except TimeoutError as exc:
                error = str(exc) or "隧道等待就绪或端到端探活超时"
            except (OSError, ValueError):
                error = "隧道进程启动失败或提前退出"
            if self._budget_reset_ready or (
                not self._e2e_probe_active
                and self.state.started_at is not None
                and time.monotonic() - self.state.started_at >= self._healthy_reset_sec
            ):
                count = 0
            limit = int(config.get("max_restart_attempts", 0))
            if limit > 0 and count >= limit:
                self.update("degraded", count=count, error=error)
                return
            delay = min(2 * 2 ** min(count, 5), self._backoff_cap_sec)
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
        self._budget_reset_ready = True
        if self.state.restart_count:
            self.state = replace(self.state, restart_count=0)
            self.on_state(self.state)
