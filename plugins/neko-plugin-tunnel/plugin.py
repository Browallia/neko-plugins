"""Neko PA remote access plugin."""

import asyncio
import hashlib
import re
import time
from collections import deque
from dataclasses import asdict

from neko_plugin_sdk import ActionResult, PluginBase, RemoteEndpoint, redact

from .drivers import TOKEN_FIELD, TunnelState, https_origin
from .drivers.cloudflare import CloudflareDriver, clear_runtime
from .drivers.tailscale import TailscaleServeDriver
from .health import LABELS, check, run_checks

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
    def __init__(self, ctx):
        super().__init__(ctx)
        self.lock = asyncio.Lock()
        self.logs = deque(maxlen=80)
        self.checks = []
        self.driver = None
        self.state = self.stopped_state()
        self.named_token_digest = self.token_digest()

    def token_digest(self):
        return hashlib.sha256(self.ctx.secrets.get(TOKEN_FIELD, "").encode()).digest()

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
        if self.state.public_url != state.public_url:
            self.checks = []
        if (self.state.mode, self.state.phase) != (state.mode, state.phase):
            self.add_log(f"{MODES[state.mode]} · {BADGES[state.phase][0]}")
        self.state = state
        self.ctx.notify_state_changed()

    def make_driver(self, config):
        mode = config["mode"]
        return DRIVERS[mode](self.ctx, mode)

    def validate_config(self, config):
        if config.get("cloudflare_public_hostname"):
            https_origin(config["cloudflare_public_hostname"])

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
            auto_start_changed = old["auto_start"] != new["auto_start"]
            tunnel_changed = any(
                old.get(key) != value
                for key, value in new.items()
                if key != "auto_start"
            ) or (
                new["mode"] == "cloudflare_named"
                and self.named_token_digest != token_digest
            )
            self.named_token_digest = token_digest
            active = self.state.phase in {"starting", "running", "reconnecting"}
            if not tunnel_changed:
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
        state = self.state
        if state.phase != "running" or not state.public_url:
            return ()
        return (RemoteEndpoint(state.public_url, "远程访问地址", state.ephemeral),)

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
        if state.public_url:
            panel["access_url"] = {
                "label": "远程访问地址",
                "url": state.public_url,
                "show_qr": True,
                "ephemeral": state.ephemeral,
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
            return {
                "ok": bool(state.public_url),
                "url": state.public_url,
                "mode": state.mode,
                "ephemeral": state.ephemeral,
                "ios_tips": [alert["text"] for alert in self.alerts()],
                "note": "请在插件页启动隧道" if not state.public_url else "",
            }
        if name == "tunnel_diagnose":
            return await self.diagnose(args.get("check_remote", True))
        raise ValueError("未知隧道工具")
