"""Webhook notification drivers using host-managed ctx.http only."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus, urlsplit

from neko_plugin_sdk import (
    PluginHttpError,
    PluginHttpTimeoutError,
    redact,
    redact_secrets,
)

Config = Mapping[str, Any]
Secrets = Mapping[str, str]

BOT_HOSTS = {
    "feishu": {"open.feishu.cn", "open.larksuite.com"},
    "wecom": {"qyapi.weixin.qq.com"},
    "dingtalk": {"oapi.dingtalk.com"},
}
PUBLIC_HOSTS = {"sctapi.ftqq.com", "api2.pushdeer.com", "ntfy.sh"}.union(*BOT_HOSTS.values())
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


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


def validate_endpoint(url: str, *, allow_fragment: bool = False) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("服务地址不能为空")
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
        host = parsed.hostname
    except ValueError:
        raise ValueError("无效的通知服务地址") from None
    if (
        not host
        or not all(host.split("."))
        or parsed.netloc.endswith(":")
        or port == 0
        or parsed.username is not None
        or "%" in parsed.netloc
        or ("#" in cleaned and not allow_fragment)
        or any(ch.isspace() or not ch.isprintable() or ch == "\\" for ch in cleaned)
        or parsed.scheme not in {"http", "https"}
    ):
        raise ValueError("无效的通知服务地址")
    if parsed.scheme == "http" and host not in LOOPBACK_HOSTS:
        raise ValueError("非本机通知服务须使用 HTTPS")
    return cleaned


def validate_bot_url(service: str, url: str) -> str:
    url = validate_endpoint(url)
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in BOT_HOSTS[service]
        or parsed.port not in (None, 443)
        or not parsed.path.strip("/")
    ):
        raise ValueError("请填写对应服务的官方 HTTPS 机器人地址")
    if service == "feishu" and (
        not re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]+", parsed.path)
        or parsed.query
    ):
        raise ValueError("请填写完整的飞书或 Lark 群机器人地址")
    return url


def validate_sendkey(key: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key):
        raise ValueError("请填写有效的 Server酱发送密钥")
    return key


async def _post(
    http: Any,
    url: str,
    payload: dict[str, Any],
    *,
    self_hosted: Config | None = None,
    headers: dict[str, str] | None = None,
):
    host = (urlsplit(url).hostname or "").encode("idna").decode("ascii").rstrip(".")
    loopback = self_hosted is not None and host in LOOPBACK_HOSTS
    private = (
        self_hosted is not None
        and self_hosted.get("allow_private_endpoints") is True
        and not loopback
        and host not in PUBLIC_HOSTS
    )
    response = await http.post(
        url,
        json=payload,
        headers=headers,
        timeout=8,
        connect_timeout=3,
        max_response_bytes=65536,
        allow_loopback=loopback,
        allow_private=private,
    )
    response.raise_for_status()
    return response


def _json_object(response: Any, label: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        raise ValueError(f"{label}返回了非 JSON 响应，请检查 Webhook 地址或网络代理") from None
    if not isinstance(data, dict):
        raise ValueError(f"{label}返回的 JSON 格式异常，请检查 Webhook 地址或网络代理")
    return data


def _markdown_body(alert: FormattedAlert) -> str:
    lines = [alert.body]
    if alert.url:
        lines.append(f"\n打开 Neko：{alert.url}")
    return "\n".join(lines)


async def send_feishu(http: Any, cfg: Config, secrets: Secrets, alert: FormattedAlert) -> tuple[bool, str]:
    url = validate_bot_url("feishu", secrets.get("feishu_webhook_url", ""))
    payload: dict[str, Any] = {
        "msg_type": "post",
        "content": {
            "post": {
                "zh_cn": {
                    "title": alert.title,
                    "content": [
                        [{"tag": "text", "text": alert.body}],
                        *(
                            [[{"tag": "a", "text": "打开 Neko", "href": alert.url}]]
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
    resp = await _post(http, url, payload)
    data = _json_object(resp, "飞书")
    if data.get("code", 0) not in (0, None) or data.get("StatusCode", 0) not in (0, None):
        return False, "飞书机器人返回错误，请检查地址与签名密钥"
    return True, ""


async def send_wecom(http: Any, cfg: Config, secrets: Secrets, alert: FormattedAlert) -> tuple[bool, str]:
    url = validate_bot_url("wecom", secrets.get("wecom_webhook_url", ""))
    content = f"**{alert.title}**\n{alert.body}"
    if alert.url:
        link = alert.url.replace("(", "%28").replace(")", "%29")
        content += f"\n[打开 Neko]({link})"
    payload = {"msgtype": "markdown", "markdown": {"content": content[:4000]}}
    resp = await _post(http, url, payload)
    data = _json_object(resp, "企业微信")
    if data.get("errcode", 0) != 0:
        return False, "企业微信机器人拒绝了消息"
    return True, ""


async def send_dingtalk(http: Any, cfg: Config, secrets: Secrets, alert: FormattedAlert) -> tuple[bool, str]:
    url = validate_bot_url("dingtalk", secrets.get("dingtalk_webhook_url", ""))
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
    resp = await _post(http, url, payload)
    data = _json_object(resp, "钉钉")
    if data.get("errcode", 0) != 0:
        return False, "钉钉机器人拒绝了消息，请检查加签或关键词设置"
    return True, ""


async def send_serverchan(http: Any, cfg: Config, secrets: Secrets, alert: FormattedAlert) -> tuple[bool, str]:
    sendkey = validate_sendkey(secrets.get("serverchan_sendkey", ""))
    url = f"https://sctapi.ftqq.com/{sendkey}.send"
    payload = {"title": alert.title[:100], "desp": _markdown_body(alert)[:4000]}
    resp = await _post(http, url, payload)
    data = _json_object(resp, "Server酱")
    if data.get("code", 0) != 0:
        return False, "Server酱推送失败"
    return True, ""


async def send_pushdeer(http: Any, cfg: Config, secrets: Secrets, alert: FormattedAlert) -> tuple[bool, str]:
    endpoint = validate_endpoint(cfg.get("pushdeer_endpoint") or "https://api2.pushdeer.com")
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
    resp = await _post(http, url, payload, self_hosted=cfg)
    data = _json_object(resp, "PushDeer")
    if data.get("code", 0) != 0:
        return False, "PushDeer 推送失败"
    return True, ""


async def send_ntfy(http: Any, cfg: Config, secrets: Secrets, alert: FormattedAlert) -> tuple[bool, str]:
    base = validate_endpoint(cfg.get("ntfy_server_url") or "https://ntfy.sh")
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
    await _post(http, url, payload, self_hosted=cfg, headers=headers or None)
    return True, ""


async def send_gotify(http: Any, cfg: Config, secrets: Secrets, alert: FormattedAlert) -> tuple[bool, str]:
    base = validate_endpoint(cfg.get("gotify_server_url", ""))
    token = secrets.get("gotify_token", "").strip()
    if not token:
        raise ValueError("请先配置 Gotify 应用令牌")
    url = f"{base.rstrip('/')}/message"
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
    await _post(http, url, payload, self_hosted=cfg, headers={"X-Gotify-Key": token})
    return True, ""


async def send_generic_webhook(
    http: Any, cfg: Config, secrets: Secrets, alert: FormattedAlert
) -> tuple[bool, str]:
    url = validate_endpoint(secrets.get("generic_webhook_url", ""))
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
            **alert.metadata,
        },
    }
    await _post(http, url, payload, self_hosted=cfg, headers=headers)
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
    cfg: Config,
    secrets: Secrets,
    alert: FormattedAlert,
) -> tuple[bool, str]:
    fn = DRIVERS.get(channel_name)
    if fn is None:
        return False, f"不支持的通道：{channel_name}"
    try:
        return await fn(http, cfg, secrets, alert)
    except ValueError as exc:
        extra = tuple(value for value in secrets.values() if value)
        return False, redact_secrets(redact(str(exc), extra))[:200]
    except PluginHttpTimeoutError:
        return False, f"{channel_name} 推送超时"
    except PluginHttpError:
        return False, f"{channel_name} 网络请求失败，请检查地址与密钥"
