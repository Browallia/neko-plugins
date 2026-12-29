"""Neko PA remote access plugin."""

import asyncio
import hashlib
import hmac
import re
import secrets
import time
from collections import deque
from contextlib import suppress
from dataclasses import asdict

from neko_plugin_sdk import (
    ActionResult,
    PluginBase,
    PluginHttpError,
    PluginHttpLimitError,
    RemoteEndpoint,
    redact,
)

from .drivers import TOKEN_FIELD, TunnelState, https_origin
from .drivers.cloudflare import CloudflareDriver, clear_runtime
from .drivers.tailscale import TailscaleServeDriver
from .health import LABELS, check, run_checks

GATEWAY_SECRET_FIELD = "origin_gateway_secret"
GATEWAY_ONLY_KEYS = frozenset({"origin_gateway_url", GATEWAY_SECRET_FIELD})

DRIVERS = {
    "tailscale_serve": TailscaleServeDriver,
    "cloudflare_named": CloudflareDriver,
    "cloudflare_quick": CloudflareDriver,
}
MODES = {
    "tailscale_serve": "Tailscale 私网访问",
    "cloudflare_named": "Cloudflare 固定地址",
    "cloudflare_quick": "Cloudflare 临时地址",
}
BADGES = {
    "stopped": ("已停止", "neutral"),
    "starting": ("启动中", "info"),
    "running": ("隧道在线", "success"),
    "reconnecting": ("重连中", "warning"),
    "degraded": ("重连已停止", "warning"),
    "error": ("启动失败", "danger"),
}
CREDENTIALS = re.compile(
    r"eyJ[A-Za-z0-9_.=-]{20,}|Bearer\s+\S+|TUNNEL_TOKEN\s*[=:]\s*[^\s,]+",
    re.IGNORECASE,
)


class TunnelPlugin(PluginBase):
    _gateway_retry_delays: tuple[float, ...] = (5.0, 15.0, 30.0)

    def __init__(self, ctx):
        super().__init__(ctx)
        self.lock = asyncio.Lock()
        self.logs = deque(maxlen=80)
        self.checks = []
        self.driver = None
        self.state = self.stopped_state()
        self.named_token_digest = self.token_digest()
        self.gateway_secret_digest = self._secret_digest(GATEWAY_SECRET_FIELD)
        self._debounce_task: asyncio.Task | None = None
        self._debounce_url: str = ""
        self._gateway_sync_task: asyncio.Task | None = None
        self._gateway_synced_for: str = ""
        self._gateway_seq: int = 0
        self._last_emitted_event: tuple[str, str] = ("", "")

    def _secret_digest(self, field: str) -> bytes:
        return hashlib.sha256(self.ctx.secrets.get(field, "").encode()).digest()

    def token_digest(self):
        return self._secret_digest(TOKEN_FIELD)

    def gateway_origin(self) -> str:
        raw = str(self.ctx.config.get("origin_gateway_url") or "").strip()
        if not raw or self.state.mode != "cloudflare_quick":
            return ""
        try:
            return https_origin(raw)
        except ValueError:
            return ""

    def effective_access_url(self) -> tuple[str, bool]:
        """Return (url, ephemeral) preferring a synced stable origin gateway when active."""
        state = self.state
        if state.phase != "running" or not state.public_url:
            return "", state.ephemeral
        gateway = self.gateway_origin()
        if gateway and self._gateway_synced_for == state.public_url:
            return gateway, False
        return state.public_url, state.ephemeral

    def _cancel_debounce(self) -> None:
        task, self._debounce_task = self._debounce_task, None
        self._debounce_url = ""
        if task is not None and not task.done():
            task.cancel()

    def _cancel_gateway_sync(self) -> None:
        task, self._gateway_sync_task = self._gateway_sync_task, None
        if task is not None and not task.done():
            task.cancel()

    def _emit_online_event(
        self, url: str, mode: str, ephemeral: bool, *, stable_url: str = ""
    ) -> None:
        key = (url, stable_url)
        if key == self._last_emitted_event:
            return
        self._last_emitted_event = key
        if hasattr(self.ctx, "emit_domain_event"):
            payload = {
                "public_url": url,
                "mode": mode,
                "ephemeral": bool(ephemeral and not stable_url),
            }
            if stable_url:
                payload["stable_url"] = stable_url
            self.ctx.emit_domain_event("tunnel.online", payload)

    def _next_gateway_seq(self) -> int:
        now_ms = time.time_ns() // 1_000_000
        self._gateway_seq = max(now_ms, self._gateway_seq + 1)
        return self._gateway_seq

    async def sync_origin_gateway(self, origin_url: str) -> bool:
        """Atomically update an optional fixed origin gateway via ordered HMAC-SHA256 + nonce."""
        gateway = self.gateway_origin()
        secret = str(self.ctx.secrets.get(GATEWAY_SECRET_FIELD) or "").strip()
        if not gateway or not secret or not getattr(self.ctx, "http", None):
            return False
        ts = str(int(time.time()))
        seq = self._next_gateway_seq()
        nonce = secrets.token_hex(16)
        sig = hmac.new(
            secret.encode(),
            f"{ts}.{seq}.{nonce}.{origin_url}".encode(),
            hashlib.sha256,
        ).hexdigest()
        try:
            response = await self.ctx.http.request(
                "PUT",
                f"{gateway}/_gate/origin",
                json={"origin": origin_url, "ts": int(ts), "seq": seq, "nonce": nonce},
                headers={
                    "X-Neko-Timestamp": ts,
                    "X-Neko-Seq": str(seq),
                    "X-Neko-Nonce": nonce,
                    "X-Neko-Signature": sig,
                },
                timeout=10,
                max_response_bytes=4096,
            )
            if 200 <= response.status_code < 300:
                self._gateway_synced_for = origin_url
                self.add_log(f"固定网关已同步至最新上游隧道：{gateway}")
                return True
            self.add_log(f"固定网关更新返回状态 {response.status_code}，将按策略在当前会话内重试")
        except (PluginHttpError, PluginHttpLimitError, OSError, TimeoutError, ValueError):
            self.add_log("固定网关更新请求失败，将按策略在当前会话内重试")
        return False

    async def _sync_gateway_with_retries(
        self, url: str, mode: str, ephemeral: bool, *, emit_fallback: bool
    ) -> None:
        try:
            gateway = self.gateway_origin()
            if not gateway:
                if emit_fallback:
                    self._emit_online_event(
                        url, mode, ephemeral, stable_url="" if ephemeral else url
                    )
                return
            if await self.sync_origin_gateway(url):
                if self.state.phase == "running" and self.state.public_url == url:
                    self._emit_online_event(url, mode, ephemeral, stable_url=gateway)
                return
            # Publish raw URL immediately on initial failure so callers are not left without access,
            # while keeping gateway sync state independent for bounded in-session retries.
            if emit_fallback and self.state.phase == "running" and self.state.public_url == url:
                self._emit_online_event(url, mode, ephemeral, stable_url="")
            for wait_sec in self._gateway_retry_delays:
                if wait_sec > 0:
                    await asyncio.sleep(wait_sec)
                if self.state.phase != "running" or self.state.public_url != url:
                    return
                gateway = self.gateway_origin()
                if not gateway or self._gateway_synced_for == url:
                    return
                if await self.sync_origin_gateway(url):
                    if self.state.phase == "running" and self.state.public_url == url:
                        self._emit_online_event(url, mode, ephemeral, stable_url=gateway)
                    return
        except asyncio.CancelledError:
            raise
        finally:
            if self._gateway_sync_task is asyncio.current_task():
                self._gateway_sync_task = None

    def _schedule_gateway_sync(
        self, url: str, mode: str, ephemeral: bool, *, emit_fallback: bool
    ) -> None:
        self._cancel_gateway_sync()
        with suppress(RuntimeError):
            self._gateway_sync_task = asyncio.create_task(
                self._sync_gateway_with_retries(
                    url, mode, ephemeral, emit_fallback=emit_fallback
                )
            )

    async def _stabilize_and_notify(
        self, url: str, mode: str, ephemeral: bool, delay: float
    ) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            if self.state.phase != "running" or self.state.public_url != url:
                return
            if self.gateway_origin():
                self._schedule_gateway_sync(url, mode, ephemeral, emit_fallback=True)
            else:
                self._emit_online_event(
                    url, mode, ephemeral, stable_url="" if ephemeral else url
                )
        except asyncio.CancelledError:
            raise
        finally:
            if self._debounce_task is asyncio.current_task():
                self._debounce_task = None
                self._debounce_url = ""

    def stopped_state(self, error=""):
        mode = self.ctx.config["mode"]
        return TunnelState(
            "error" if error else "stopped",
            mode,
            ephemeral=mode == "cloudflare_quick",
            last_error=error,
        )

    def add_log(self, line):
        sanitized = redact(line)
        for value in self.ctx.secrets.values():
            if value:
                sanitized = sanitized.replace(value, "[已隐藏]")
        self.logs.append(CREDENTIALS.sub("[已隐藏]", sanitized)[:512])
        self.ctx.notify_state_changed()

    def update(self, state):
        prev_url = self.state.public_url
        prev_phase = self.state.phase
        if prev_url != state.public_url:
            self.checks = []
            self._gateway_synced_for = ""
            self._cancel_gateway_sync()
        if (self.state.mode, prev_phase) != (state.mode, state.phase):
            self.add_log(f"{MODES[state.mode]} · {BADGES[state.phase][0]}")
        self.state = state
        self.ctx.notify_state_changed()
        if state.phase != "running" or not state.public_url:
            self._cancel_debounce()
            self._cancel_gateway_sync()
            return
        # Do not cancel an in-flight debounce/sync when only restart_count or probe_notice updates on the same running URL.
        if (
            self._debounce_task is not None
            and not self._debounce_task.done()
            and self._debounce_url == state.public_url
        ):
            return
        if (
            state.public_url == prev_url
            and prev_phase == "running"
            and self._last_emitted_event[0] == state.public_url
        ):
            return
        debounce = max(0.0, float(self.ctx.config.get("online_debounce_sec", 5)))
        if debounce <= 0 and not self.gateway_origin():
            self._emit_online_event(
                state.public_url,
                state.mode,
                bool(state.ephemeral),
                stable_url="" if state.ephemeral else state.public_url,
            )
            return
        self._cancel_debounce()
        with suppress(RuntimeError):
            self._debounce_url = state.public_url
            self._debounce_task = asyncio.create_task(
                self._stabilize_and_notify(
                    state.public_url, state.mode, bool(state.ephemeral), debounce
                )
            )

    def make_driver(self, config):
        mode = config["mode"]
        return DRIVERS[mode](self.ctx, mode)

    def validate_config(self, config):
        if config.get("cloudflare_public_hostname"):
            https_origin(config["cloudflare_public_hostname"])
        if config.get("origin_gateway_url"):
            https_origin(config["origin_gateway_url"])

    def local_url(self):
        host = self.ctx.host_info
        if not host or not 0 < host.port <= 65535:
            raise ValueError("无法找到本机 Neko 的访问端口")
        if host.bind_host not in ("127.0.0.1", "localhost", "0.0.0.0", "::", ""):
            raise ValueError("远程连接需要先能在这台电脑上打开 Neko，请检查本机访问设置")
        return f"http://127.0.0.1:{host.port}"

    def preflight(self, driver, config, secrets):
        local_url = self.local_url()
        try:
            self.ctx.host_info.require_token(strong=driver.exposes_public_internet)
        except ValueError as exc:
            raise ValueError(
                f"{str(exc).replace('宿主 AGENT_TOKEN', 'Neko 访问口令')}。请在 Neko 的启动配置里设置随机长口令"
            ) from None
        if not self.ctx.services or driver.binary_name not in self.ctx.spawn_allowed:
            raise ValueError("宿主未授权启动此服务")
        driver.validate_config(config, secrets)
        return local_url

    async def on_load(self):
        if self.ctx.data_dir:
            await asyncio.to_thread(clear_runtime, self.ctx.data_dir)
        if self.ctx.config["auto_start"]:
            async with self.lock:
                await self.start_locked(automatic=True)

    async def on_unload(self):
        await self.stop_tunnel()

    async def on_config_changed(self, old, new):
        async with self.lock:
            token_digest = self.token_digest()
            gw_secret_digest = self._secret_digest(GATEWAY_SECRET_FIELD)
            auto_start_changed = old["auto_start"] != new["auto_start"]
            gateway_changed = (
                old.get("origin_gateway_url") != new.get("origin_gateway_url")
                or self.gateway_secret_digest != gw_secret_digest
            )
            tunnel_changed = any(
                old.get(key) != value
                for key, value in new.items()
                if key != "auto_start" and key not in GATEWAY_ONLY_KEYS
            ) or (
                new["mode"] == "cloudflare_named"
                and self.named_token_digest != token_digest
            )
            self.named_token_digest = token_digest
            self.gateway_secret_digest = gw_secret_digest
            active = self.state.phase in {"starting", "running", "reconnecting"}
            if not tunnel_changed:
                if gateway_changed:
                    self._gateway_synced_for = ""
                    self._cancel_gateway_sync()
                    if (
                        self.state.phase == "running"
                        and self.state.public_url
                        and self.gateway_origin()
                        and str(self.ctx.secrets.get(GATEWAY_SECRET_FIELD) or "").strip()
                    ):
                        self._schedule_gateway_sync(
                            self.state.public_url,
                            self.state.mode,
                            bool(self.state.ephemeral),
                            emit_fallback=False,
                        )
                    self.ctx.notify_state_changed()
                if auto_start_changed and new["auto_start"] and not active:
                    await self.start_locked(automatic=True)
                return
            restart = active or new["auto_start"]
            await self.stop_locked()
            self.logs.clear()
            if restart:
                await self.start_locked(automatic=True)

    async def start_tunnel(self):
        async with self.lock:
            return await self.start_locked()

    async def start_locked(self, *, automatic=False):
        if self.state.phase in {"starting", "running", "reconnecting"}:
            return ActionResult(True, "隧道已经在运行或启动中")
        config, secrets = self.ctx.config, self.ctx.secrets
        driver = self.make_driver(config)
        try:
            if automatic and driver.exposes_public_internet:
                raise ValueError("高危：公网隧道须手动确认启动，请核对域名与访问控制。")
            local_url = self.preflight(driver, config, secrets)
            env = await driver.detect_env()
            if not env.ready:
                raise ValueError(
                    env.detail if env.installed else f"{env.detail}。{env.install_hint}"
                )
            if config != self.ctx.config or secrets != self.ctx.secrets:
                raise ValueError("配置已变更，请重新启动隧道")
            self.driver = driver
            await driver.start(local_url, config, secrets, self.update, self.add_log)
        except ValueError as exc:
            self.update(self.stopped_state(str(exc)))
            return ActionResult(False, error=str(exc))
        self.checks = []
        return ActionResult(True, "已提交启动，等待隧道就绪")

    async def stop_tunnel(self):
        async with self.lock:
            await self.stop_locked()
            return ActionResult(True, "隧道已停止")

    async def stop_locked(self):
        self._cancel_debounce()
        self._cancel_gateway_sync()
        self._gateway_synced_for = ""
        self._last_emitted_event = ("", "")
        if self.driver:
            await self.driver.stop()
            self.driver = None
        self.checks = []
        self.update(self.stopped_state())

    async def check_environment(self):
        result = await self.make_driver(self.ctx.config).detect_env()
        message = (
            result.detail
            if result.installed
            else f"{result.detail}。{result.install_hint}"
        )
        data = asdict(result)
        self.checks = [check("env", "pass" if result.ready else "fail", message)]
        self.ctx.notify_state_changed()
        return ActionResult(
            result.ready,
            message=message if result.ready else "",
            error="" if result.ready else message,
            data=data,
        )

    def alerts(self):
        mode = self.state.mode
        exposure = "私网设备可访问本机服务" if mode == "tailscale_serve" else "本机服务将暴露到公网"
        alerts = [{"tone": "warning", "text": f"高危：{exposure}。启动前核对口令和访问范围，不用时请停止隧道。"}]
        info = self.ctx.host_info
        if self.state.last_error:
            alerts.append({"tone": "warning", "text": self.state.last_error})
        if self.state.probe_notice:
            alerts.append({"tone": "warning", "text": self.state.probe_notice})
        if info and info.token_strength == "weak" and mode == "tailscale_serve":
            alerts.append(
                {
                    "tone": "warning",
                    "text": "当前访问口令强度较低，请尽快更换为随机长口令。",
                }
            )
        if info and info.bind_host in {"0.0.0.0", "::"}:
            alerts.append(
                {
                    "tone": "warning",
                    "text": "当前允许局域网直接访问 Neko。若只想通过远程连接访问，可在 Neko 启动配置中关闭局域网直连。",
                }
            )
        if self.state.ephemeral:
            alerts.append(
                {
                    "tone": "warning",
                    "text": "临时地址重启后会变，且不支持实时打字输出。请勿添加到主屏幕或用于健康同步。",
                }
            )
        else:
            if mode == "tailscale_serve":
                alerts.append(
                    {
                        "tone": "info",
                        "text": "手机和电脑须加入同一个 Tailscale 私有网络；切换到其他 VPN 或代理可能会断开连接。",
                    }
                )
            if self.state.public_url:
                alerts.append(
                    {
                        "tone": "info",
                        "text": "固定访问地址可配置到 Bark 跳转或 iOS 快捷指令。",
                    }
                )
        if self.state.public_url:
            alerts.append(
                {
                    "tone": "info",
                    "text": "扫码打开后，输入 Neko 的访问口令。添加到 iPhone 主屏幕后，首次从图标打开时需再输入一次。",
                }
            )
        return alerts

    def get_remote_endpoints(self):
        url, ephemeral = self.effective_access_url()
        if not url:
            return ()
        return (RemoteEndpoint(url, "远程访问地址", ephemeral),)

    def get_status_panel(self):
        state = self.state
        label, tone = BADGES[state.phase]
        strength = self.ctx.host_info.token_strength if self.ctx.host_info else "unknown"
        auth = {"strong": "强", "weak": "弱", "none": "未配置"}.get(strength, "未确认")
        summary = f"{MODES[state.mode]} · 口令强度：{auth}"
        if state.restart_count:
            summary += f" · 重连 {state.restart_count} 次"
        current_checks = {item["id"]: item for item in self.checks}
        panel = {
            "phase": state.phase,
            "badge": {"label": label, "tone": tone},
            "summary": summary,
            "alerts": self.alerts(),
            "checklist": [
                current_checks.get(key) or check(key, "pending", "") for key in LABELS
            ],
            "logs": list(self.logs),
        }
        access_url, ephemeral = self.effective_access_url()
        if access_url:
            panel["access_url"] = {
                "label": "远程访问地址",
                "url": access_url,
                "show_qr": True,
                "ephemeral": ephemeral,
            }
        return panel

    async def diagnose(self, check_remote):
        async with self.lock:
            try:
                local_url = self.local_url()
            except ValueError:
                local_url = ""
            state = self.state
            checks = await run_checks(
                self.ctx.http,
                self.make_driver(self.ctx.config),
                self.ctx.host_info,
                local_url,
                state,
                check_remote,
            )
            if state.public_url == self.state.public_url:
                self.checks = checks
                self.ctx.notify_state_changed()
            overall = (
                "fail"
                if any(item["status"] == "fail" for item in checks)
                else "warn"
                if any(item["status"] != "pass" for item in checks)
                else "pass"
            )
            return {
                "ok": overall != "fail",
                "overall": overall,
                "checks": checks,
                "suggested_fixes": [
                    item["detail"]
                    for item in checks
                    if item["status"] in {"warn", "fail"}
                ],
                "recent_logs": list(self.logs),
            }

    async def run_health_check(self):
        data = await self.diagnose(True)
        return ActionResult(
            data["ok"],
            "连接检查已完成",
            "" if data["ok"] else "请查看状态面板中的失败项",
            data,
        )

    async def invoke_tool(self, name, args):
        state = self.state
        if name == "tunnel_status":
            return {
                "ok": True,
                **asdict(state),
                "uptime_sec": int(time.monotonic() - state.started_at)
                if state.started_at is not None
                else 0,
                "token_strength": self.ctx.host_info.token_strength
                if self.ctx.host_info
                else "none",
                "warnings": [
                    alert["text"]
                    for alert in self.alerts()
                    if alert["tone"] == "warning"
                ],
            }
        if name == "tunnel_get_access_url":
            access_url, ephemeral = self.effective_access_url()
            return {
                "ok": bool(access_url),
                "url": access_url,
                "raw_url": state.public_url,
                "mode": state.mode,
                "ephemeral": ephemeral,
                "ios_tips": [alert["text"] for alert in self.alerts()],
                "note": "请在插件页启动隧道" if not access_url else "",
            }
        if name == "tunnel_diagnose":
            return await self.diagnose(args.get("check_remote", True))
        raise ValueError("未知隧道工具")
