"""Neko PA remote access plugin."""

import asyncio
import hashlib
import hmac
import json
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
    RemoteEndpoint,
    atomic_write_text,
    redact,
    redact_secrets,
)

from .drivers import TOKEN_FIELD, TunnelState, https_origin
from .drivers.cloudflare import CloudflareDriver, clear_runtime
from .drivers.tailscale import TailscaleServeDriver
from .health import LABELS, check, run_checks

GATEWAY_SECRET_FIELD = "origin_gateway_secret"
GATEWAY_ONLY_KEYS = frozenset({"origin_gateway_url", GATEWAY_SECRET_FIELD})
GATEWAY_CLOCK_SKEW = 300  # Must match the Worker timestamp window.
MAX_SAFE_INTEGER = 2**53 - 1  # The Worker validates JavaScript safe integers.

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


def _gateway_order(record) -> tuple[int, int] | None:
    if not isinstance(record, dict):
        return None
    ts, seq = record.get("last_ts"), record.get("last_seq")
    if type(ts) is not int or not 0 <= ts < 2**32:
        return None
    if type(seq) is not int or not 0 <= seq < MAX_SAFE_INTEGER:
        return None
    return ts, seq


def _matching_gateway_receipt(response, origin: str, seq: int) -> bool:
    if response.status_code != 200:
        return False
    try:
        receipt = response.json()
        return (
            isinstance(receipt, dict)
            and receipt.get("ok") is True
            and type(receipt.get("seq")) is int
            and receipt["seq"] == seq
            and isinstance(receipt.get("origin"), str)
            and https_origin(receipt["origin"].strip().rstrip("/")) == https_origin(origin)
        )
    except (ValueError, RecursionError):
        return False


class TunnelPlugin(PluginBase):
    _event_retry_delays = (1.0, 5.0, 15.0)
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
        self._gateway_binding: tuple[str, str] | None = None
        self._event_retry_task: asyncio.Task | None = None
        self._event_attempted: tuple[str, str] | None = None
        self._stopping_tasks: set[asyncio.Task] = set()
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
        if gateway and self._gateway_binding == (gateway, state.public_url):
            return gateway, False
        return state.public_url, state.ephemeral

    def _track_cancelled_task(self, task: asyncio.Task | None) -> None:
        if task is not None and not task.done():
            self._stopping_tasks.add(task)
            task.add_done_callback(self._stopping_tasks.discard)
            task.cancel()

    def _cancel_debounce(self) -> None:
        task, self._debounce_task = self._debounce_task, None
        self._debounce_url = ""
        self._track_cancelled_task(task)

    def _cancel_gateway_sync(self) -> None:
        task, self._gateway_sync_task = self._gateway_sync_task, None
        self._track_cancelled_task(task)

    async def _drain_stopping_tasks(self) -> None:
        tasks = [task for task in self._stopping_tasks if not task.done()]
        if not tasks:
            self._stopping_tasks.clear()
            return
        finishing = asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.shield(finishing)
        except asyncio.CancelledError:
            await finishing
            raise

    def _cancel_event_retry(self) -> None:
        task, self._event_retry_task = self._event_retry_task, None
        self._event_attempted = None
        self._track_cancelled_task(task)

    def _emit_online_event(
        self, url: str, mode: str, ephemeral: bool, *, stable_url: str = ""
    ) -> None:
        # New state supersedes any notification still waiting for a subscriber.
        key = (url, stable_url)
        if key == self._event_attempted:
            return
        self._cancel_event_retry()
        emit = getattr(self.ctx, "emit_domain_event", None)
        if key == self._last_emitted_event or emit is None:
            return
        self._event_attempted = key
        payload = {"public_url": url, "mode": mode, "ephemeral": bool(ephemeral and not stable_url)}
        if stable_url:
            payload["stable_url"] = stable_url

        def deliver() -> bool:
            if emit("tunnel.online", payload) is True:
                self._last_emitted_event = key
                return True
            return False

        async def retry() -> None:
            try:
                for delay in self._event_retry_delays:
                    await asyncio.sleep(delay)
                    if deliver():
                        return
            finally:
                if self._event_retry_task is asyncio.current_task():
                    self._event_retry_task = None

        if not deliver() and self._event_retry_delays:
            self._event_retry_task = asyncio.create_task(retry())

    def _gateway_orders(self, gateway):
        path = self.ctx.data_dir / "gateway_sync_state.json"
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("Invalid gateway sync state file")
        try:
            orders = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            orders = {}
        if not isinstance(orders, dict):
            raise ValueError("Invalid gateway sync state")
        key = hashlib.sha256(gateway.encode()).hexdigest()
        return path, orders, key

    def _reserve_gateway_order(
        self, gateway: str, server_order: tuple[int, int] | None
    ) -> tuple[int, int]:
        # A cancelled PUT can still arrive. Reserve its sequence, not its timestamp.
        path, orders, key = self._gateway_orders(gateway)
        record = orders.get(key, {})
        if not isinstance(record, dict):
            raise ValueError("Invalid gateway sync state")
        previous = _gateway_order({
            "last_ts": record.get("confirmed_ts", 0),
            "last_seq": record.get("last_seq", 0 if key not in orders else None),
        })
        if previous is None:
            raise ValueError("Invalid gateway sync state")
        confirmed_ts, previous_seq = previous
        server_ts, server_seq = server_order or (0, 0)
        now = int(time.time())
        # Legacy last_ts entries were unconfirmed attempts. Ignore them, and
        # never let a saved timestamp force a request outside the Worker window.
        ts = now
        for confirmed in (confirmed_ts, server_ts):
            if confirmed <= now + GATEWAY_CLOCK_SKEW:
                ts = max(ts, confirmed)
        seq = max(previous_seq, server_seq) + 1
        orders[key] = {"confirmed_ts": confirmed_ts, "last_seq": seq}
        atomic_write_text(path, json.dumps(orders))
        return ts, seq

    def _confirm_gateway_order(self, gateway, ts, seq):
        path, orders, key = self._gateway_orders(gateway)
        if orders[key]["last_seq"] == seq:
            orders[key]["confirmed_ts"] = ts
            atomic_write_text(path, json.dumps(orders))

    async def _put_gateway_origin(self, gateway, secret, origin_url, ts, seq):
        nonce = secrets.token_hex(16)
        sig = hmac.new(
            secret.encode(),
            f"{ts}.{seq}.{nonce}.{origin_url}".encode(),
            hashlib.sha256,
        ).hexdigest()
        return await self.ctx.http.request(
            "PUT",
            f"{gateway}/_gate/origin",
            json={"origin": origin_url, "ts": ts, "seq": seq, "nonce": nonce},
            headers={
                "X-Neko-Timestamp": str(ts),
                "X-Neko-Seq": str(seq),
                "X-Neko-Nonce": nonce,
                "X-Neko-Signature": sig,
            },
            timeout=10,
            max_response_bytes=4096,
        )

    async def sync_origin_gateway(self, origin_url: str, *, early_fallback: bool = False) -> bool:
        """Send ordered, signed updates within one bounded retry budget."""
        gateway = self.gateway_origin()
        secret = str(self.ctx.secrets.get(GATEWAY_SECRET_FIELD) or "").strip()
        if not gateway or not secret or not self.ctx.data_dir or not self.ctx.http:
            return False
        server_order = None
        for retry_delay in (*self._gateway_retry_delays, None):
            if self.state.phase != "running" or self.state.public_url != origin_url:
                return False
            try:
                ts, seq = self._reserve_gateway_order(gateway, server_order)
            except (OSError, ValueError, RecursionError):
                self.add_log("固定网关同步状态读写失败，未发送更新，请检查插件数据目录")
                return False
            try:
                response = await self._put_gateway_origin(gateway, secret, origin_url, ts, seq)
                if _matching_gateway_receipt(response, origin_url, seq):
                    if (self.state.phase != "running" or self.state.public_url != origin_url
                            or self.gateway_origin() != gateway):
                        return False
                    self._confirm_gateway_order(gateway, ts, seq)
                    self._gateway_binding = (gateway, origin_url)
                    self.checks = []
                    self.add_log(f"固定网关已同步至最新上游隧道：{gateway}")
                    return True
                if response.status_code == 409:
                    if server_order is None and retry_delay is not None:
                        with suppress(ValueError, RecursionError):
                            conflict = json.loads(response.text)
                            if isinstance(conflict, dict) and conflict.get("error") == "stale_update":
                                server_order = _gateway_order(conflict)
                        if server_order is not None:
                            # Spend the next attempt immediately, at most once per sync.
                            continue
                    self.add_log("固定网关拒绝了更新顺序，请检查系统时间和网关版本")
                    return False
                if 200 <= response.status_code < 300:
                    self.add_log("固定网关未确认本次更新，继续使用临时地址")
                else:
                    self.add_log(f"固定网关更新返回状态 {response.status_code}")
            except (PluginHttpError, OSError, ValueError):
                self.add_log("固定网关更新请求失败")
            if retry_delay is None:
                break
            if early_fallback:
                self._emit_online_event(origin_url, self.state.mode, self.state.ephemeral)
                early_fallback = False
            if retry_delay > 0:
                await asyncio.sleep(retry_delay)
        return False

    async def _sync_gateway_and_notify(
        self, url: str, mode: str, ephemeral: bool, *, early_fallback: bool
    ) -> None:
        try:
            gateway = self.gateway_origin()
            synced = await self.sync_origin_gateway(url, early_fallback=early_fallback)
            if self.state.phase == "running" and self.state.public_url == url:
                self._emit_online_event(url, mode, ephemeral, stable_url=gateway if synced else "")
        finally:
            if self._gateway_sync_task is asyncio.current_task():
                self._gateway_sync_task = None

    def _schedule_gateway_sync(
        self, url: str, mode: str, ephemeral: bool, *, early_fallback: bool
    ) -> None:
        self._cancel_gateway_sync()
        if not self.gateway_origin() or not str(self.ctx.secrets.get(GATEWAY_SECRET_FIELD) or "").strip():
            self._emit_online_event(url, mode, ephemeral, stable_url="" if ephemeral else url)
            return
        with suppress(RuntimeError):
            self._gateway_sync_task = asyncio.create_task(
                self._sync_gateway_and_notify(
                    url, mode, ephemeral, early_fallback=early_fallback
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
            self._schedule_gateway_sync(url, mode, ephemeral, early_fallback=True)
        except asyncio.CancelledError:
            raise
        finally:
            if self._debounce_task is asyncio.current_task():
                self._debounce_task = None
                self._debounce_url = ""

    def _sanitize_text(self, text: str) -> str:
        extra = tuple(value for value in self.ctx.secrets.values() if value)
        sanitized = redact_secrets(redact(text, extra))
        return CREDENTIALS.sub("[已隐藏]", sanitized)

    def stopped_state(self, error=""):
        mode = self.ctx.config["mode"]
        return TunnelState(
            "error" if error else "stopped",
            mode,
            ephemeral=mode == "cloudflare_quick",
            last_error=self._sanitize_text(error) if error else "",
        )

    def add_log(self, line):
        self.logs.append(self._sanitize_text(line)[:512])
        self.ctx.notify_state_changed()

    def update(self, state):
        prev_url = self.state.public_url
        prev_phase = self.state.phase
        if prev_url != state.public_url or prev_phase != state.phase:
            self.checks = []
            self._gateway_binding = None
            self._cancel_event_retry()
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
            and (
                self._gateway_sync_task is not None
                or self._event_attempted is not None
                or self._last_emitted_event[0] == state.public_url
            )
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
                    self._gateway_binding = None
                    self.checks = []
                    self._cancel_event_retry()
                    self._cancel_gateway_sync()
                    await self._drain_stopping_tasks()
                    if (
                        self.state.phase == "running"
                        and self.state.public_url
                        and self.state.mode == "cloudflare_quick"
                        and self._debounce_task is None
                    ):
                        self._schedule_gateway_sync(
                            self.state.public_url,
                            self.state.mode,
                            bool(self.state.ephemeral),
                            early_fallback=False,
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
            sanitized_error = self._sanitize_text(str(exc))
            self.update(self.stopped_state(sanitized_error))
            return ActionResult(False, error=sanitized_error)
        self.checks = []
        return ActionResult(True, "已提交启动，等待隧道就绪")

    async def stop_tunnel(self):
        async with self.lock:
            await self.stop_locked()
            return ActionResult(True, "隧道已停止")

    async def stop_locked(self):
        self._cancel_debounce()
        self._cancel_gateway_sync()
        self._cancel_event_retry()
        await self._drain_stopping_tasks()
        self._gateway_binding = None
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
        access_url, ephemeral = self.effective_access_url()
        has_gateway = bool(access_url and access_url != state.public_url)
        panel = {
            "phase": state.phase,
            "badge": {"label": label, "tone": tone},
            "summary": summary,
            "alerts": self.alerts(),
            "checklist": [
                current_checks.get(key) or check(key, "pending", "") for key in LABELS
                if has_gateway or not key.startswith("gateway_")
            ],
            "logs": list(self.logs),
        }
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
            access = self.effective_access_url()
            gateway = access[0] if access[0] and access[0] != state.public_url else ""
            checks = await run_checks(
                self.ctx.http,
                self.make_driver(self.ctx.config),
                self.ctx.host_info,
                local_url,
                state,
                check_remote,
                gateway=gateway,
            )
            if (state.phase, state.public_url, access) == (
                self.state.phase, self.state.public_url, self.effective_access_url()
            ):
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
