"""Read-only diagnostics without host authentication credentials."""

import asyncio
import json
from urllib.parse import urlsplit

import httpx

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


async def event_headers(client, origin):
    try:
        async with asyncio.timeout(5):
            async with client.stream(
                "GET", f"{origin}/api/events", headers={"Accept-Encoding": "identity"}
            ) as result:
                return result.status_code, result.headers
    except (httpx.HTTPError, TimeoutError):
        return None, httpx.Headers()


async def run_checks(driver, info, local_url, state, check_remote):
    env = await driver.detect_env()
    weak = info and info.token_configured and info.token_strength == "weak"
    strong = info and info.token_configured and info.token_strength == "strong"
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
        if remote:
            remote_manifest, (status, headers) = await asyncio.gather(
                manifest(client, remote, remote=True), event_headers(client, remote)
            )
            checks.append(remote_manifest)
            if status == 401:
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
            status, headers = None, httpx.Headers()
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
        elif remote and status is None:
            checks.append(check("sse", "warn", "远程无响应，无法核验 SSE"))
        elif remote and status == 200:
            unbuffered = (
                headers.get("content-type", "").split(";")[0] == "text/event-stream"
                and headers.get("x-accel-buffering") == "no"
                and headers.get("content-encoding", "identity") == "identity"
            )
            checks.append(
                check(
                    "sse",
                    "warn" if unbuffered else "fail",
                    "收到流式响应头，但鉴权边界异常"
                    if unbuffered
                    else "缺少非缓冲 SSE 响应头或响应已压缩",
                )
            )
        else:
            local_status, local_headers = (
                await event_headers(client, local_url) if local_url else (None, {})
            )
            local_unbuffered = (
                local_status == 200
                and local_headers.get("content-type", "").split(";")[0]
                == "text/event-stream"
                and local_headers.get("x-accel-buffering") == "no"
            )
            detail = (
                "本地 SSE 响应头符合预期，需在已登录客户端验证远程首帧"
                if local_unbuffered
                else "本地和远程的 SSE 首帧均需使用已认证客户端验证"
            )
            if headers.get("content-encoding", "identity") != "identity":
                detail += "。远程未鉴权响应经过压缩"
            checks.append(check("sse", "warn", detail))
    return checks
