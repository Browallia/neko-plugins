"""Cloudflare Tunnel through the host supervisor and a private log pipe."""

import asyncio
import base64
import inspect
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from uuid import UUID

from . import TOKEN_FIELD, PermanentError, SupervisedDriver, https_origin

QUICK_URL = re.compile(r"https://[a-z0-9][a-z0-9-]{0,62}\.trycloudflare\.com(?![\w.-])")
BAD_TOKEN = re.compile(
    r"unauthori[sz]ed|invalid tunnel token|tunnel token is not valid", re.I
)


class CloudflareDriver(SupervisedDriver):
    binary_name = "cloudflared"
    exposes_public_internet = True
    minimum_version = (2025, 4, 0)
    install_hint = (
        "macOS: brew install cloudflared。Linux: https://pkg.cloudflare.com/。"
        "Windows: winget install --id Cloudflare.cloudflared"
    )

    def __init__(self, ctx, mode_id):
        self.ephemeral = mode_id == "cloudflare_quick"
        super().__init__(ctx, mode_id)

    def validate_config(self, config, secrets):
        super().validate_config(config, secrets)
        if self.ephemeral:
            if config.get("acknowledge_quick_ephemeral") is not True:
                raise ValueError("请先确认 Quick Tunnel 重启会更换访问地址")
        else:
            https_origin(config.get("cloudflare_public_hostname", ""))
            if not secrets.get(TOKEN_FIELD):
                raise ValueError("请先填写 Cloudflare Tunnel Token")
            try:
                token = json.loads(
                    base64.b64decode(secrets[TOKEN_FIELD], validate=True)
                )
                UUID(token["t"])
                if not token["a"] or not base64.b64decode(token["s"], validate=True):
                    raise ValueError
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise ValueError(
                    "Cloudflare Tunnel Token 格式无效，请从 Cloudflare 后台复制"
                ) from exc

    def command(self, local_url, config, directory, *, use_logfile=True):
        args = [
            "tunnel",
            "--config",
            str(directory / "config.yml"),
            "--no-autoupdate",
        ]
        if use_logfile:
            args.extend(["--logfile", str(directory / "cloudflared.log")])
        args.extend(["--protocol", config["cloudflare_protocol"]])
        edge_ip = str(config.get("cloudflare_edge_ip_version") or "auto").strip()
        if edge_ip in {"4", "6"}:
            args.extend(["--edge-ip-version", edge_ip])
        if self.ephemeral:
            return [*args, "--url", local_url], None
        return [*args, "run"], {"TUNNEL_TOKEN": TOKEN_FIELD}

    async def run_once(self, local_url, config, count):
        if not self.ctx.services or not self.ctx.data_dir:
            raise PermanentError("需要 Neko PA 服务监督器")
        self.ctx.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        runtime = self.ctx.data_dir / "runtime"
        runtime.mkdir(mode=0o700, exist_ok=True)
        # TemporaryDirectory cleans up on normal shutdown. The host watchdog
        # kills the writer on abrupt host exit and on_load removes old pipes.
        with tempfile.TemporaryDirectory(prefix="cf-", dir=runtime) as temp:
            directory = Path(temp)
            (directory / "config.yml").write_text("{}\n", encoding="utf-8")
            if hasattr(os, "mkfifo"):
                fifo = directory / "cloudflared.log"
                os.mkfifo(fifo, 0o600)
                reader_fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                try:
                    # Keep a writer open so a delayed child open does not signal EOF.
                    keep_open = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                    try:
                        await self.run_logged(
                            local_url, config, count, directory, reader_fd
                        )
                    finally:
                        os.close(keep_open)
                finally:
                    os.close(reader_fd)
            else:
                if self._supports_capture_output():
                    await self.run_piped(local_url, config, count, directory)
                else:
                    await self.run_tailed_file(local_url, config, count, directory)

    def _supports_capture_output(self) -> bool:
        spawn_fn = getattr(self.ctx.services, "spawn", None)
        if spawn_fn is None:
            return False
        try:
            params = inspect.signature(spawn_fn).parameters
        except (TypeError, ValueError):
            return False
        if "capture_output" in params:
            return True
        return any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    def _make_line_parser(self, config, ready, auth_failure, shared=None):
        """Return an isolated per-stream line parser sharing only connection readiness state."""
        state = shared if shared is not None else {"quick_url": "", "connected": False}
        pending = bytearray()
        truncated = False

        def feed(chunk: bytes) -> bool:
            nonlocal truncated
            for index, segment in enumerate(chunk.split(b"\n")):
                if index:
                    if not truncated:
                        line = pending.decode(errors="replace").rstrip("\r")
                        # Quick credentials are provider-generated and unknown
                        # to SecretStore; omit lines that could dump its API body.
                        if "Error unmarshaling QuickTunnel response" not in line:
                            self.on_log(line)
                        if not auth_failure.done() and BAD_TOKEN.search(line):
                            auth_failure.set_result(None)
                        if self.ephemeral and (match := QUICK_URL.search(line)):
                            state["quick_url"] = match[0]
                        if "Registered tunnel connection" in line:
                            state["connected"] = True
                        if not ready.done():
                            if auth_failure.done():
                                ready.set_result("")
                            elif state["connected"] and (
                                state["quick_url"] or not self.ephemeral
                            ):
                                ready.set_result(
                                    state["quick_url"]
                                    or https_origin(
                                        config["cloudflare_public_hostname"]
                                    )
                                )
                    pending.clear()
                    truncated = False
                if len(pending) + len(segment) > 8192:
                    truncated = True
                    pending.clear()
                if not truncated:
                    pending.extend(segment)
            return bool(chunk)

        return feed

    async def _drain_readers(self, readers: list[asyncio.Task]) -> None:
        if not readers:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*readers, return_exceptions=True), timeout=2.0
            )
        except TimeoutError:
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    async def run_piped(self, local_url, config, count, directory):
        """Windows / non-FIFO fallback: read stdout and stderr with independent line buffers."""
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        auth_failure = loop.create_future()
        shared = {"quick_url": "", "connected": False}

        args, secret_env = self.command(local_url, config, directory, use_logfile=False)
        process = None
        exited = None
        liveness = None
        readers: list[asyncio.Task] = []
        try:
            process = await self.spawn(
                config, args, secret_env=secret_env, capture_output=True
            )

            async def _pump(stream, feed):
                if stream is None:
                    return
                while chunk := await stream.read(4096):
                    feed(chunk)

            for stream in (
                getattr(process, "stderr", None),
                getattr(process, "stdout", None),
            ):
                if stream is not None:
                    stream_feed = self._make_line_parser(
                        config, ready, auth_failure, shared=shared
                    )
                    readers.append(asyncio.create_task(_pump(stream, stream_feed)))

            exited = asyncio.create_task(process.wait())
            done, _ = await asyncio.wait(
                {ready, exited, auth_failure},
                timeout=25,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if exited in done:
                await self._drain_readers(readers)
            if auth_failure.done():
                raise PermanentError("Cloudflare 拒绝连接，请检查 Tunnel Token")
            if not done:
                raise TimeoutError
            if ready in done and exited not in done:
                public_url = ready.result()
                self.update("running", count=count, url=public_url)
                liveness = asyncio.create_task(
                    self.watch_liveness(public_url, config, is_private=False)
                )
                done, _ = await asyncio.wait(
                    {exited, auth_failure, liveness},
                    timeout=60,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    self.reset_retry_count()
                    done, _ = await asyncio.wait(
                        {exited, auth_failure, liveness},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                if exited.done():
                    await self._drain_readers(readers)
                if auth_failure.done():
                    raise PermanentError("Cloudflare 拒绝连接，请检查 Tunnel Token")
                if liveness.done() and not liveness.cancelled():
                    reason = liveness.result()
                    if reason:
                        raise TimeoutError(reason)
        finally:
            try:
                if liveness:
                    liveness.cancel()
                    await asyncio.gather(liveness, return_exceptions=True)
                if process:
                    await process.stop()
                if exited:
                    await exited
            finally:
                for task in readers:
                    task.cancel()
                if readers:
                    await asyncio.gather(*readers, return_exceptions=True)
                ready.cancel()
                auth_failure.cancel()

    async def run_tailed_file(self, local_url, config, count, directory):
        """Windows fallback for hosts whose ServiceSupervisor.spawn lacks capture_output."""
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        auth_failure = loop.create_future()
        feed = self._make_line_parser(config, ready, auth_failure)
        log_path = directory / "cloudflared.log"
        log_path.touch(mode=0o600, exist_ok=True)
        offset = 0

        def drain() -> bool:
            nonlocal offset
            try:
                with log_path.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read(8192)
                    offset = fh.tell()
            except OSError:
                return False
            return feed(chunk) if chunk else False

        async def _tail_loop() -> None:
            while True:
                while drain():
                    pass
                await asyncio.sleep(0.05)

        args, secret_env = self.command(local_url, config, directory, use_logfile=True)
        process = None
        exited = None
        liveness = None
        tailer = asyncio.create_task(_tail_loop())
        try:
            process = await self.spawn(config, args, secret_env=secret_env)
            exited = asyncio.create_task(process.wait())
            done, _ = await asyncio.wait(
                {ready, exited, auth_failure},
                timeout=25,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if exited in done:
                while drain():
                    pass
            if auth_failure.done():
                raise PermanentError("Cloudflare 拒绝连接，请检查 Tunnel Token")
            if not done:
                raise TimeoutError
            if ready in done and exited not in done:
                public_url = ready.result()
                self.update("running", count=count, url=public_url)
                liveness = asyncio.create_task(
                    self.watch_liveness(public_url, config, is_private=False)
                )
                done, _ = await asyncio.wait(
                    {exited, auth_failure, liveness},
                    timeout=60,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    self.reset_retry_count()
                    done, _ = await asyncio.wait(
                        {exited, auth_failure, liveness},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                if exited.done():
                    while drain():
                        pass
                if auth_failure.done():
                    raise PermanentError("Cloudflare 拒绝连接，请检查 Tunnel Token")
                if liveness.done() and not liveness.cancelled():
                    reason = liveness.result()
                    if reason:
                        raise TimeoutError(reason)
        finally:
            try:
                if liveness:
                    liveness.cancel()
                    await asyncio.gather(liveness, return_exceptions=True)
                if process:
                    await process.stop()
                if exited:
                    await exited
            finally:
                tailer.cancel()
                await asyncio.gather(tailer, return_exceptions=True)
                ready.cancel()
                auth_failure.cancel()

    async def run_logged(self, local_url, config, count, directory, reader_fd):
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        auth_failure = loop.create_future()
        feed = self._make_line_parser(config, ready, auth_failure)

        def drain():
            try:
                chunk = os.read(reader_fd, 4096)
            except BlockingIOError:
                return False
            return feed(chunk)

        args, secret_env = self.command(local_url, config, directory)
        loop.add_reader(reader_fd, drain)
        process = None
        exited = None
        liveness = None
        try:
            process = await self.spawn(config, args, secret_env=secret_env)
            exited = asyncio.create_task(process.wait())
            done, _ = await asyncio.wait(
                {ready, exited, auth_failure},
                timeout=25,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if exited in done:
                while drain():
                    pass
            if auth_failure.done():
                raise PermanentError("Cloudflare 拒绝连接，请检查 Tunnel Token")
            if not done:
                raise TimeoutError
            if ready in done and exited not in done:
                public_url = ready.result()
                self.update("running", count=count, url=public_url)
                liveness = asyncio.create_task(
                    self.watch_liveness(public_url, config, is_private=False)
                )
                done, _ = await asyncio.wait(
                    {exited, auth_failure, liveness},
                    timeout=60,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    self.reset_retry_count()
                    done, _ = await asyncio.wait(
                        {exited, auth_failure, liveness},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                if exited.done():
                    while drain():
                        pass
                if auth_failure.done():
                    raise PermanentError("Cloudflare 拒绝连接，请检查 Tunnel Token")
                if liveness.done() and not liveness.cancelled():
                    reason = liveness.result()
                    if reason:
                        raise TimeoutError(reason)
        finally:
            if liveness:
                liveness.cancel()
                await asyncio.gather(liveness, return_exceptions=True)
            try:
                if process:
                    await process.stop()
                if exited:
                    await exited
            finally:
                loop.remove_reader(reader_fd)
                ready.cancel()
                auth_failure.cancel()


def clear_runtime(data_dir):
    runtime = data_dir / "runtime"
    if runtime.is_dir() and not runtime.is_symlink():
        for path in runtime.glob("cf-*"):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
