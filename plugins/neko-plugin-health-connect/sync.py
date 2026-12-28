"""WebDAV puller for `neko_simple_v1` / Health Connect JSON files via ctx.http."""

from __future__ import annotations

import base64
import hashlib
import json
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from neko_plugin_sdk import PluginHttpError, PluginHttpTimeoutError

from .adapters import InputError, parse_payload
from .db import HealthStore

MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_FILES_PER_SYNC = 40


def validate_webdav_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlsplit(cleaned)
    if (
        not parsed.hostname
        or parsed.port == 0
        or parsed.username is not None
        or any(ch.isspace() or ch in "\\?#" for ch in cleaned)
        or parsed.scheme != "https"
    ):
        raise ValueError("WebDAV 目录地址必须是有效的 HTTPS 地址")
    return cleaned.rstrip("/") + "/"


def _basic_auth(username: str, password: str) -> str:
    raw = f"{username}:{password}".encode()
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _extract_json_hrefs(xml_bytes: bytes, base_url: str) -> list[str]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError("WebDAV 目录列表 XML 格式无效") from exc
    base_parts = urlsplit(base_url)
    base_path = base_parts.path.rstrip("/") + "/"
    urls: list[str] = []
    for elem in root.iter():
        if not elem.tag.lower().endswith("href") or not elem.text:
            continue
        href = elem.text.strip()
        full = urljoin(base_url, href)
        parts = urlsplit(full)
        if parts.scheme != "https" or parts.netloc != base_parts.netloc:
            continue
        if not parts.path.startswith(base_path):
            continue
        name = unquote(parts.path.rsplit("/", 1)[-1])
        if name.lower().endswith(".json") and not name.startswith("."):
            urls.append(full)
    return sorted(set(urls))[-MAX_FILES_PER_SYNC:]


async def pull_webdav(
    http: Any,
    store: HealthStore,
    *,
    base_url: str,
    username: str,
    password: str,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, int]:
    endpoint = validate_webdav_url(base_url)
    if not username or not password:
        raise ValueError("请先填写 WebDAV 账号和应用专用密码")
    headers = {"Authorization": _basic_auth(username, password), "Depth": "1"}
    try:
        listing = await http.request(
            "PROPFIND",
            endpoint,
            headers=headers,
            timeout=15,
            connect_timeout=5,
            max_response_bytes=1024 * 1024,
        )
        listing.raise_for_status()
    except PluginHttpTimeoutError as exc:
        raise ValueError("连接 WebDAV 超时，请稍后重试") from exc
    except PluginHttpError as exc:
        raise ValueError("无法读取 WebDAV 目录，请检查地址与密码") from exc

    file_urls = _extract_json_hrefs(listing.content, endpoint)
    imported_files = duplicates = rejected = days_total = sleep_total = workouts_total = 0

    for file_url in file_urls:
        try:
            resp = await http.get(
                file_url,
                headers={"Authorization": _basic_auth(username, password)},
                timeout=15,
                connect_timeout=5,
                max_response_bytes=MAX_JSON_BYTES,
            )
            resp.raise_for_status()
            raw_bytes = resp.content
            digest = hashlib.sha256(raw_bytes).hexdigest()
            if store.has_ingested(digest):
                duplicates += 1
                continue
            payload = json.loads(raw_bytes.decode("utf-8-sig"))
            bundle = parse_payload(payload, tz_name=tz_name)
            counts = store.upsert_bundle(
                daily=bundle.daily,
                sleep=bundle.sleep,
                workouts=bundle.workouts,
                source="webdav",
                payload_sha256=digest,
            )
            if counts["duplicate"]:
                duplicates += 1
            else:
                imported_files += 1
                days_total += counts["days"]
                sleep_total += counts["sleep"]
                workouts_total += counts["workouts"]
        except (PluginHttpError, ValueError, InputError, UnicodeError):
            rejected += 1

    return {
        "discovered": len(file_urls),
        "imported_files": imported_files,
        "duplicates": duplicates,
        "rejected": rejected,
        "days": days_total,
        "sleep": sleep_total,
        "workouts": workouts_total,
    }
