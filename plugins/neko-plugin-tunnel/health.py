"""Read-only diagnostics without host authentication credentials."""

import asyncio
import json
import re
from urllib.parse import urlsplit

import httpx

SSE_FRAME_END = re.compile(rb"\r?\n\r?\n")
SSE_DATA_LINE = re.compile(rb"(?m)^data:")
SSE_FRAME_LIMIT = 64 * 1024

LABELS = {
    "env": "本机依赖",
    "auth": "宿主 AGENT_TOKEN 强度",
    "local": "本地回环",
    "https": "远程 HTTPS 与证书",
    "auth_boundary": "未鉴权拦截",
    "sse": "SSE 非缓冲",
}


def check(key, status, detail):
    return {"id": key, "label": LABELS[key], "status": status, "detail": detail}


async def manifest(client, origin, *, remote=False):
    key = "https" if remote else "local"
    try:
        async with asyncio.timeout(7 if remote else 3):
            async with client.stream(
                "GET", f"{origin}/manifest.webmanifest"
            ) as response:
                status = response.status_code
                if remote and 300 <= status < 400:
                    domain = (
                        urlsplit(response.headers.get("location", "")).hostname or ""
                    )
                    if domain.endswith(".cloudflareaccess.com"):
                        return check(
                            key,
                            "fail",
                            "Cloudflare Access 要求登录，请检查 PWA 和快捷指令的访问策略",
                        )
                if status != 200:
                    return check(key, "fail", f"Web App Manifest 返回 HTTP {status}")
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    data.extend(chunk)
                    if len(data) > 64 * 1024:
                        return check(key, "fail", "Web App Manifest 过大")
                parsed = json.loads(data)
                if not isinstance(parsed, dict) or not (
                    "name" in parsed or "short_name" in parsed
                ):
                    return check(key, "fail", "响应缺少 PWA 名称字段")
    except (httpx.HTTPError, TimeoutError, ValueError):
        return check(
            key,
            "fail",
            "请求失败，请检查域名、证书和入口配置"
            if remote
            else "回环请求失败，请检查宿主端口和前端构建",
        )
    return check(key, "pass", "Web App Manifest HTTP 200，JSON 有效")


def unbuffered(headers):
    return (
        headers.get("content-encoding", "identity").strip().lower() == "identity"
        and headers.get("x-accel-buffering", "no").strip().lower() == "no"
    )


async def event_response(client, origin, *, read_frame):
    try:
        async with asyncio.timeout(5):
            async with client.stream(
                "GET", f"{origin}/api/events", headers={"Accept-Encoding": "identity"}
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
    except (httpx.HTTPError, TimeoutError):
        return None, httpx.Headers(), False


def check_sse(local_event, remote_event, token_configured):
    expected = 401 if token_configured else 200
    for label, event in (("本地", local_event), ("远程", remote_event)):
        if event is None:
            continue
        status, headers, first_frame = event
        if status is None:
            return check("sse", "fail", f"{label} /api/events 请求失败或超时")
        if status != expected:
            if token_configured and status == 200:
                return check(
                    "sse", "fail", f"{label} /api/events 未鉴权即返回 HTTP 200"
                )
            return check(
                "sse",
                "fail",
                f"{label} /api/events 返回 HTTP {status}，预期 {expected}",
            )
        if not unbuffered(headers):
            return check("sse", "fail", f"{label} /api/events 响应启用了压缩或代理缓冲")
        if not token_configured and not first_frame:
            return check(
                "sse", "fail", f"{label} /api/events 缺少 text/event-stream 或有效首帧"
            )
    if token_configured:
        if remote_event is None:
            return check("sse", "warn", "本地鉴权门禁正常，待核验远程 /api/events")
        return check(
            "sse", "pass", "鉴权门禁与路径透传正常，登录态完整首帧流可在浏览器端验证"
        )
    return check(
        "sse",
        "pass",
        "已收到" + ("本地和远程" if remote_event else "本地") + " SSE 首帧",
    )


async def run_checks(driver, info, local_url, state, check_remote):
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
            "已配置高熵令牌"
            if strong
            else "请用 openssl rand -base64 32 生成新的宿主令牌",
        ),
    ]
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, verify=True
    ) as client:
        local = (
            await manifest(client, local_url)
            if local_url
            else check("local", "fail", "无法读取宿主回环端口")
        )
        checks.append(local)
        remote = state.public_url if check_remote else ""
        remote_event = None
        if remote:
            remote_manifest, remote_event = await asyncio.gather(
                manifest(client, remote, remote=True),
                event_response(
                    client,
                    remote,
                    read_frame=not token_configured and not state.ephemeral,
                ),
            )
            checks.append(remote_manifest)
            status = remote_event[0]
            if not token_configured:
                checks.append(check("auth_boundary", "skip", "宿主未配置 AGENT_TOKEN"))
            elif status == 401:
                checks.append(check("auth_boundary", "pass", "未携带令牌，HTTP 401"))
            else:
                checks.append(
                    check(
                        "auth_boundary",
                        "fail",
                        f"预期 HTTP 401，实际 HTTP {status}"
                        if status
                        else "远程入口无响应",
                    )
                )
        else:
            reason = "隧道尚未就绪" if check_remote else "本次未请求远程入口"
            checks.extend(
                check(key, "skip", reason) for key in ("https", "auth_boundary")
            )

        if state.ephemeral:
            checks.append(
                check(
                    "sse",
                    "fail",
                    "Cloudflare Quick Tunnel 不支持 SSE，请使用 Named Tunnel 或 Tailscale Serve",
                )
            )
        elif not local_url:
            checks.append(check("sse", "fail", "无法读取宿主回环端口"))
        else:
            local_event = await event_response(
                client, local_url, read_frame=not token_configured
            )
            checks.append(check_sse(local_event, remote_event, token_configured))
    return checks
