"""Manage a foreground, Tailnet-only Tailscale Serve session."""

import asyncio
import json
from dataclasses import replace

from . import PermanentError, SupervisedDriver, https_origin


class TailscaleServeDriver(SupervisedDriver):
    binary_name = "tailscale"
    exposes_public_internet = False
    minimum_version = (1, 52, 0)
    install_hint = (
        "macOS: brew install tailscale。Linux: https://tailscale.com/download/linux"
    )

    async def detect_env(self):
        result = await super().detect_env()
        if not result.ready:
            return result
        try:
            status = json.loads(
                await self.probe(result.binary_path, "status", "--json")
            )
            node = status.get("Self") or {}
            dns_name = node.get("DNSName", "").rstrip(".").lower()
            logged_in = status.get("BackendState") == "Running"
            domains = status.get("CertDomains") or []
            cert_ready = dns_name.endswith(".ts.net") and any(
                domain.rstrip(".").lower() == dns_name for domain in domains
            )
            if not logged_in:
                return replace(
                    result,
                    logged_in=False,
                    ready=False,
                    detail="请先登录并启动 Tailscale",
                )
            if not cert_ready:
                return replace(
                    result,
                    logged_in=True,
                    ready=False,
                    detail="请开启 MagicDNS 和 HTTPS Certificates",
                )
            https_origin(f"https://{dns_name}")
        except (OSError, ValueError, TimeoutError, AttributeError, TypeError):
            return replace(
                result, ready=False, detail="无法读取 Tailscale 守护进程状态"
            )
        return replace(result, logged_in=True, dns_name=dns_name)

    async def serve_config(self, binary):
        config = json.loads(await self.probe(binary, "serve", "status", "--json")) or {}
        if not isinstance(config, dict):
            raise ValueError("无效的 Tailscale Serve 配置")
        return config

    @staticmethod
    def uses_port(config, port):
        return (
            str(port) in (config.get("TCP") or {})
            or any(key.endswith(f":{port}") for key in (config.get("Web") or {}))
            or any(
                key.endswith(f":{port}") and enabled
                for key, enabled in (config.get("AllowFunnel") or {}).items()
            )
        )

    @staticmethod
    def matches(config, host_port, local_url):
        web = config.get("Web") or {}
        handlers = web.get(host_port, {}).get("Handlers") or {}
        return (
            set(handlers) == {"/"}
            and handlers["/"].get("Proxy", "").rstrip("/") == local_url
        )

    async def run_once(self, local_url, config, count):
        env = await self.detect_env()
        if not env.ready:
            raise PermanentError(env.detail)
        if not self.ctx.services:
            raise PermanentError("需要 Neko PA 0.6.0 服务监督器")
        port = config["tailscale_https_port"]
        host_port = f"{env.dns_name}:{port}"
        initial = await self.serve_config(env.binary_path)
        foreground = initial.get("Foreground") or {}
        if any(
            self.uses_port(entry, port) for entry in (initial, *foreground.values())
        ):
            raise PermanentError(
                "Tailscale 端口已有 Serve 或 Funnel 配置，请选择其他端口"
            )
        process = None
        session = None
        try:
            process = await self.ctx.services.spawn(
                self.binary_name, ["serve", f"--https={port}", local_url]
            )
            async with asyncio.timeout(15):
                while process.returncode is None:
                    status = await self.serve_config(env.binary_path)
                    if self.uses_port(status, port):
                        raise PermanentError(
                            "Tailscale 端口出现其他 Serve 或 Funnel 配置"
                        )
                    for key, entry in (status.get("Foreground") or {}).items():
                        if key not in foreground and self.matches(
                            entry, host_port, local_url
                        ):
                            if entry.get("AllowFunnel"):
                                raise PermanentError("检测到 Funnel，已停止私有隧道")
                            session = key
                            self.update(
                                "running",
                                count=count,
                                url=https_origin(f"https://{host_port}"),
                            )
                            break
                    if session:
                        break
                    await asyncio.sleep(0.25)
            if session:
                await self.watch_session(
                    process, env, port, session, host_port, local_url
                )
        finally:
            if process:
                await process.stop()
            if session:
                await self.verify_session_closed(env.binary_path, session)

    async def watch_session(self, process, env, port, session, host_port, local_url):
        ready_at = asyncio.get_running_loop().time()
        while process.returncode is None:
            status = await self.serve_config(env.binary_path)
            entry = (status.get("Foreground") or {}).get(session, {})
            if not self.matches(entry, host_port, local_url):
                raise ValueError("Tailscale Serve 会话已失效")
            if self.uses_port(status, port) or entry.get("AllowFunnel"):
                raise PermanentError("Tailscale 端口出现其他 Serve 或 Funnel 配置")
            if asyncio.get_running_loop().time() - ready_at >= 60:
                self.reset_retry_count()
            await asyncio.sleep(2)

    async def verify_session_closed(self, binary, session):
        # tailscaled drops this session when its IPN bus watcher disconnects.
        # "serve off" targets persistent config and cannot remove this session.
        try:
            async with asyncio.timeout(3):
                while session in (
                    (await self.serve_config(binary)).get("Foreground") or {}
                ):
                    await asyncio.sleep(0.2)
        except (OSError, ValueError, TimeoutError):
            self.on_log("无法确认 Tailscale 前台会话已回收，请检查本机 Serve 状态")
