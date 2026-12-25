"""Read-only diagnostics without host authentication credentials."""

import asyncio
import re
from urllib.parse import urlsplit

from neko_plugin_sdk import PluginHttpError, PluginHttpLimitError

SSE_FRAME_END = re.compile(rb"\r?\n\r?\n")
SSE_DATA_LINE = re.compile(rb"(?m)^data:")
SSE_FRAME_LIMIT = 64 * 1024

LABELS = {
    "env": "本机连接程序",
    "auth": "访问口令强度",
    "local": "本机访问",
    "https": "远程安全连接",
    "auth_boundary": "未登录访问保护",
    "sse": "实时回复连接检查",
}


def check(key, status, detail):
    return {"id": key, "label": LABELS[key], "status": status, "detail": detail}


async def manifest(http, origin, *, remote=False, private=False):
    key = "https" if remote else "local"
    try:
        async with http.stream(
            "GET",
            f"{origin}/manifest.webmanifest",
            timeout=7 if remote else 3,
            max_response_bytes=64 * 1024,
            allow_loopback=not remote,
            allow_private=private,
        ) as response:
            status = response.status_code
            if remote and 300 <= status < 400:
                domain = urlsplit(response.headers.get("location", "")).hostname or ""
                if domain.endswith(".cloudflareaccess.com"):
                    return check(
                        key,
                        "fail",
                        "Cloudflare 要求额外登录，请检查从主屏幕或快捷指令打开时的访问设置",
                    )
            if status != 200:
                return check(key, "fail", f"无法读取桌面图标配置（网页错误 {status}）")
            parsed = await response.json()
            if not isinstance(parsed, dict) or not (
                "name" in parsed or "short_name" in parsed
            ):
                return check(key, "fail", "桌面图标配置缺少应用名称")
    except PluginHttpLimitError:
        return check(key, "fail", "桌面图标配置过大")
    except (PluginHttpError, ValueError):
        return check(
            key,
            "fail",
            "请求失败，请检查域名、证书和入口配置"
            if remote
            else "无法从本机打开 Neko，请检查 Neko 是否正在运行、页面能否打开",
        )
    return check(key, "pass", "桌面图标配置正常")


def unbuffered(headers):
    return (
        headers.get("content-encoding", "identity").strip().lower() == "identity"
        and headers.get("x-accel-buffering", "no").strip().lower() == "no"
    )


async def event_response(http, origin, *, read_frame, remote=False, private=False):
    try:
        async with http.stream(
            "GET",
            f"{origin}/api/events",
            timeout=5,
            max_response_bytes=SSE_FRAME_LIMIT,
            allow_loopback=not remote,
            allow_private=private,
        ) as result:
            status, headers = result.status_code, result.headers
            if (
                read_frame
                and status == 200
                and unbuffered(headers)
                and headers.get("content-type", "").split(";")[0].strip().lower()
                == "text/event-stream"
            ):
                data = bytearray()
                frame_start = 0
                async for chunk in result.aiter_bytes():
                    # A CRLF frame delimiter can straddle two chunks.
                    scan_start = max(frame_start, len(data) - 3)
                    data.extend(chunk[: SSE_FRAME_LIMIT - len(data)])
                    for end in SSE_FRAME_END.finditer(data, scan_start):
                        if SSE_DATA_LINE.search(data, frame_start, end.start()):
                            return status, headers, True
                        frame_start = end.end()
                    if len(data) >= SSE_FRAME_LIMIT:
                        break
            return status, headers, False
    except PluginHttpError:
        return None, {}, False


def check_sse(local_event, remote_event, token_configured):
    expected = 401 if token_configured else 200
    for label, event in (("本地", local_event), ("远程", remote_event)):
        if event is None:
            continue
        status, headers, first_frame = event
        if status is None:
            return check("sse", "fail", f"{label}实时回复连接请求失败或超时")
        if status != expected:
            if token_configured and status == 200:
                return check(
                    "sse", "fail", f"{label}实时回复连接未拦截未登录访问"
                )
            return check(
                "sse",
                "fail",
                f"{label}实时回复连接返回了意外结果（网页状态 {status}，预期 {expected}）",
            )
        if not unbuffered(headers):
            return check("sse", "fail", f"{label}连接启用了压缩或暂存回复，可能无法逐字显示")
        if not token_configured and not first_frame:
            return check(
                "sse", "fail", f"{label}连接未收到第一段实时更新"
            )
    if token_configured:
        if remote_event is None:
            return check("sse", "warn", "本机能拦截未登录访问，远程连接尚未检查")
        return check(
            "sse", "pass", "本机和远程均能拦截未登录访问。请登录后试发一条消息，确认回复是否逐字显示。"
        )
    return check(
        "sse",
        "pass",
        "已收到" + ("本地和远程" if remote_event else "本地") + "连接发来的第一段实时更新",
    )


async def run_checks(http, driver, info, local_url, state, check_remote):
    env = await driver.detect_env()
    token_configured = bool(info and info.token_configured)
    weak = token_configured and info.token_strength == "weak"
    strong = token_configured and info.token_strength == "strong"
    checks = [
        check(
            "env",
            "pass" if env.ready else "fail",
            env.detail if env.installed else f"{env.detail}。{env.install_hint}",
        ),
        check(
            "auth",
            "pass"
            if strong
            else "warn"
            if weak and not driver.exposes_public_internet
            else "fail",
            "已设置高强度的访问口令"
            if strong
            else "请在 Neko 的启动配置里设置随机长口令",
        ),
    ]
    local = (
        await manifest(http, local_url)
        if local_url
        else check("local", "fail", "无法找到本机 Neko 的访问端口")
    )
    checks.append(local)
    remote = state.public_url if check_remote else ""
    remote_event = None
    if remote:
        private = state.mode == "tailscale_serve" and (
            urlsplit(remote).hostname or ""
        ).endswith(".ts.net")
        remote_manifest, remote_event = await asyncio.gather(
            manifest(http, remote, remote=True, private=private),
            event_response(
                http,
                remote,
                remote=True,
                private=private,
                read_frame=not token_configured and not state.ephemeral,
            ),
        )
        checks.append(remote_manifest)
        status = remote_event[0]
        if not token_configured:
            checks.append(check("auth_boundary", "skip", "Neko 未设置访问口令"))
        elif status == 401:
            checks.append(check("auth_boundary", "pass", "远程地址已拦截未登录访问"))
        else:
            checks.append(
                check(
                    "auth_boundary",
                    "fail",
                    f"未登录访问未得到预期的拦截结果（网页状态 {status}）"
                    if status
                    else "远程入口无响应",
                )
            )
    else:
        reason = "隧道尚未就绪" if check_remote else "本次未请求远程入口"
        checks.extend(check(key, "skip", reason) for key in ("https", "auth_boundary"))

    if state.ephemeral:
        checks.append(
            check(
                "sse",
                "fail",
                "Cloudflare 临时地址不支持实时打字输出，请改用固定地址或 Tailscale 私网访问",
            )
        )
    elif not local_url:
        checks.append(check("sse", "fail", "无法找到本机 Neko 的访问端口"))
    else:
        local_event = await event_response(
            http, local_url, read_frame=not token_configured
        )
        checks.append(check_sse(local_event, remote_event, token_configured))
    return checks
