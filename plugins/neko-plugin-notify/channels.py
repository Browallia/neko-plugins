"""Outbound Android push channel drivers using host-managed ctx.http only."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus, urlencode, urlsplit

from neko_plugin_sdk import PluginHttpError, PluginHttpTimeoutError


@dataclass(frozen=True)
class FormattedAlert:
    raw_title: str
    title: str
    body: str
    tag: str
    category: str
    event_name: str
    severity: str
    url: str
    metadata: dict[str, Any]


def validate_endpoint(url: str, *, allow_private_http: bool = False) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("服务地址不能为空")
    parsed = urlsplit(cleaned)
    if (
        not parsed.hostname
        or parsed.port == 0
        or parsed.username is not None
        or any(ch.isspace() or ch == "\\" for ch in cleaned)
        or parsed.scheme not in {"http", "https"}
    ):
        raise ValueError("无效的通知服务地址")
    is_loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme == "http" and not is_loopback and not allow_private_http:
        raise ValueError("远程通知服务须使用 HTTPS")
    return cleaned


def _http_flags(url: str) -> dict[str, bool]:
    host = (urlsplit(url).hostname or "").lower()
    loopback = host in {"localhost", "127.0.0.1", "::1"}
    return {"allow_loopback": loopback, "allow_private": not loopback}


def _markdown_body(alert: FormattedAlert) -> str:
    lines = [alert.body]
    if alert.url:
        lines.append(f"\n打开 Neko：{alert.url}")
    return "\n".join(lines)


async def send_feishu(http: Any, cfg: dict[str, Any], secrets: dict[str, str], alert: FormattedAlert) -> tuple[bool, str]:
    url = validate_endpoint(secrets.get("feishu_webhook_url", ""))
    payload: dict[str, Any] = {
        "msg_type": "post",
        "content": {
            "post": {
                "zh_cn": {
                    "title": alert.title,
                    "content": [
                        [{"tag": "text", "text": alert.body}],
                        *(
                            [[{"tag": "a", "text": "点此打开 Neko PWA", "href": alert.url}]]
                            if alert.url
                            else []
                        ),
                    ],
                }
            }
        },
    }
    sign_secret = secrets.get("feishu_sign_secret", "").strip()
    if sign_secret:
        ts = str(int(time.time()))
        to_sign = f"{ts}\n{sign_secret}".encode()
        digest = hmac.new(to_sign, digestmod=hashlib.sha256).digest()
        payload["timestamp"] = ts
        payload["sign"] = base64.b64encode(digest).decode("ascii")
    resp = await http.post(url, json=payload, timeout=8, connect_timeout=3, max_response_bytes=65536, **_http_flags(url))
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("code", 0) not in (0, None) and data.get("StatusCode", 0) != 0:
        return False, "飞书机器人返回错误，请检查地址与签名密钥"
    return True, ""


async def send_wecom(http: Any, cfg: dict[str, Any], secrets: dict[str, str], alert: FormattedAlert) -> tuple[bool, str]:
    url = validate_endpoint(secrets.get("wecom_webhook_url", ""))
    content = f"**{alert.title}**\n{alert.body}"
    if alert.url:
        content += f"\n[打开 Neko PWA]({alert.url})"
    payload = {"msgtype": "markdown", "markdown": {"content": content[:4000]}}
    resp = await http.post(url, json=payload, timeout=8, connect_timeout=3, max_response_bytes=65536, **_http_flags(url))
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("errcode", 0) != 0:
        return False, "企业微信机器人拒绝了消息"
    return True, ""


async def send_dingtalk(http: Any, cfg: dict[str, Any], secrets: dict[str, str], alert: FormattedAlert) -> tuple[bool, str]:
    url = validate_endpoint(secrets.get("dingtalk_webhook_url", ""))
    sign_secret = secrets.get("dingtalk_sign_secret", "").strip()
    if sign_secret:
        ts = str(int(time.time() * 1000))
        digest = hmac.new(sign_secret.encode("utf-8"), f"{ts}\n{sign_secret}".encode(), hashlib.sha256).digest()
        sign = quote_plus(base64.b64encode(digest).decode("ascii"))
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}timestamp={ts}&sign={sign}"
    payload = {
        "msgtype": "markdown",
        "markdown": {
            "title": alert.title[:100],
            "text": f"### {alert.title}\n\n{_markdown_body(alert)}"[:4000],
        },
    }
    resp = await http.post(url, json=payload, timeout=8, connect_timeout=3, max_response_bytes=65536, **_http_flags(url))
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("errcode", 0) != 0:
        return False, "钉钉机器人拒绝了消息，请检查加签或关键词设置"
    return True, ""


async def send_serverchan(http: Any, cfg: dict[str, Any], secrets: dict[str, str], alert: FormattedAlert) -> tuple[bool, str]:
    sendkey = secrets.get("serverchan_sendkey", "").strip()
    if not sendkey:
        raise ValueError("请先配置 Server酱发送密钥")
    url = f"https://sctapi.ftqq.com/{sendkey}.send"
    payload = {"title": alert.title[:100], "desp": _markdown_body(alert)[:4000]}
    resp = await http.post(url, json=payload, timeout=8, connect_timeout=3, max_response_bytes=65536)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("code", 0) != 0:
        return False, "Server酱推送失败"
    return True, ""


async def send_pushdeer(http: Any, cfg: dict[str, Any], secrets: dict[str, str], alert: FormattedAlert) -> tuple[bool, str]:
    endpoint = validate_endpoint(cfg.get("pushdeer_endpoint") or "https://api2.pushdeer.com", allow_private_http=True)
    key = secrets.get("pushdeer_key", "").strip()
    if not key:
        raise ValueError("请先配置 PushDeer 推送密钥")
    url = endpoint.rstrip("/") + "/message/push"
    payload = {
        "pushkey": key,
        "text": alert.title[:120],
        "desp": _markdown_body(alert)[:4000],
        "type": "markdown",
    }
    resp = await http.post(url, json=payload, timeout=8, connect_timeout=3, max_response_bytes=65536, **_http_flags(url))
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("code", 0) != 0:
        return False, "PushDeer 推送失败"
    return True, ""


async def send_ntfy(http: Any, cfg: dict[str, Any], secrets: dict[str, str], alert: FormattedAlert) -> tuple[bool, str]:
    base = validate_endpoint(cfg.get("ntfy_server_url") or "https://ntfy.sh", allow_private_http=True)
    topic = str(cfg.get("ntfy_topic") or "").strip().strip("/")
    if not topic or "/" in topic or any(c.isspace() for c in topic):
        raise ValueError("请先配置有效的 ntfy 主题名")
    url = base.rstrip("/") + "/"
    priority = {"info": 2, "normal": 3, "warning": 4, "urgent": 5}.get(alert.severity, 3)
    headers: dict[str, str] = {}
    if token := secrets.get("ntfy_token", "").strip():
        headers["Authorization"] = f"Bearer {token}"
    payload: dict[str, Any] = {
        "topic": topic,
        "title": alert.title[:120],
        "message": alert.body[:4000],
        "priority": priority,
        "tags": ["neko", alert.category],
    }
    if alert.url:
        payload["click"] = alert.url
    resp = await http.post(
        url,
        json=payload,
        headers=headers or None,
        timeout=8,
        connect_timeout=3,
        max_response_bytes=65536,
        **_http_flags(url),
    )
    resp.raise_for_status()
    return True, ""


async def send_gotify(http: Any, cfg: dict[str, Any], secrets: dict[str, str], alert: FormattedAlert) -> tuple[bool, str]:
    base = validate_endpoint(cfg.get("gotify_server_url", ""), allow_private_http=True)
    token = secrets.get("gotify_token", "").strip()
    if not token:
        raise ValueError("请先配置 Gotify 应用令牌")
    url = f"{base.rstrip('/')}/message?{urlencode({'token': token})}"
    priority = {"info": 2, "normal": 5, "warning": 7, "urgent": 9}.get(alert.severity, 5)
    extras: dict[str, Any] = {
        "neko::meta": {
            "tag": alert.tag,
            "category": alert.category,
            "event": alert.event_name,
            "severity": alert.severity,
        }
    }
    if alert.url:
        extras["client::notification"] = {"click": {"url": alert.url}}
    payload = {
        "title": alert.title[:120],
        "message": alert.body[:4000],
        "priority": priority,
        "extras": extras,
    }
    resp = await http.post(
        url,
        json=payload,
        headers={"X-Gotify-Key": token},
        timeout=8,
        connect_timeout=3,
        max_response_bytes=65536,
        **_http_flags(url),
    )
    resp.raise_for_status()
    return True, ""


async def send_generic_webhook(
    http: Any, cfg: dict[str, Any], secrets: dict[str, str], alert: FormattedAlert
) -> tuple[bool, str]:
    url = validate_endpoint(cfg.get("generic_webhook_url", ""), allow_private_http=True)
    headers: dict[str, str] = {}
    if token := secrets.get("generic_webhook_token", "").strip():
        headers["Authorization"] = f"Bearer {token}"
    payload = {
        "title": alert.title,
        "raw_title": alert.raw_title,
        "body": alert.body,
        "url": alert.url,
        "neko_meta": {
            "tag": alert.tag,
            "category": alert.category,
            "event": alert.event_name,
            "severity": alert.severity,
            "hyperos_channel": "urgent" if alert.severity == "urgent" else "default",
            **alert.metadata,
        },
    }
    resp = await http.post(
        url, json=payload, headers=headers, timeout=8, connect_timeout=3, max_response_bytes=65536, **_http_flags(url)
    )
    resp.raise_for_status()
    return True, ""


DRIVERS = {
    "feishu": send_feishu,
    "wecom": send_wecom,
    "dingtalk": send_dingtalk,
    "serverchan": send_serverchan,
    "pushdeer": send_pushdeer,
    "ntfy": send_ntfy,
    "gotify": send_gotify,
    "webhook": send_generic_webhook,
}


async def dispatch_channel(
    channel_name: str,
    http: Any,
    cfg: dict[str, Any],
    secrets: dict[str, str],
    alert: FormattedAlert,
) -> tuple[bool, str]:
    fn = DRIVERS.get(channel_name)
    if fn is None:
        return False, f"不支持的通道：{channel_name}"
    try:
        return await fn(http, cfg, secrets, alert)
    except ValueError as exc:
        return False, str(exc)
    except PluginHttpTimeoutError:
        return False, f"{channel_name} 推送超时"
    except PluginHttpError:
        return False, f"{channel_name} 网络请求失败，请检查地址与密钥"
