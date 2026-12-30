"""WebDAV puller for `neko_simple_v1` / Health Connect JSON files via ctx.http."""

from __future__ import annotations

import asyncio
import base64
import posixpath
import re
import time
import xml.etree.ElementTree as ET
from contextlib import suppress
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from neko_plugin_sdk import (
    PluginHttpError,
    PluginHttpLimitError,
    PluginHttpTimeoutError,
)

from .adapters import InputError
from .db import HealthStore

MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_XML_BYTES = 1024 * 1024
XML_TOO_LARGE = "WebDAV 目录列表 XML 超过 1 MiB 大小限制"
MAX_FILES_PER_SYNC = 40
NO_VALIDATOR_RECHECK_SEC = 300
BATCH_DEADLINE_SEC = 25.0


def _decoded_path(path: str) -> str:
    # Disallow escaped separators, NUL and '%' (a second decoding pass must be inert).
    if re.search(r"%(?:2f|5c|00|25|(?![0-9a-f]{2}))", path, re.IGNORECASE):
        raise ValueError("WebDAV 路径含有无效的编码")
    decoded = unquote(path, errors="strict")
    if (
        "\\" in decoded
        or any(ord(char) < 32 for char in decoded)
        or any(part in (".", "..") for part in decoded.split("/"))
    ):
        raise ValueError("WebDAV 路径含有无效的目录或字符")
    return posixpath.normpath(decoded or "/")


def validate_webdav_url(url: str) -> str:
    cleaned = (url or "").strip()
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        raise ValueError("WebDAV 目录地址必须是有效的 HTTPS 地址") from None
    if (
        not parsed.hostname
        or parsed.username is not None
        or any(ch.isspace() or ord(ch) < 32 or ch in "\\?#" for ch in cleaned)
        or parsed.scheme != "https"
    ):
        raise ValueError("WebDAV 目录地址必须是有效的 HTTPS 地址")
    try:
        valid_port = parsed.port != 0 and not parsed.netloc.endswith(":")
    except ValueError:
        valid_port = False
    if not valid_port:
        raise ValueError("WebDAV 目录地址端口无效")
    _decoded_path(parsed.path)
    return cleaned.rstrip("/") + "/"


def _basic_auth(username: str, password: str) -> str:
    raw = f"{username}:{password}".encode()
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _extract_json_entries(xml_bytes: bytes, base_url: str) -> list[tuple[str, str, str]]:
    """Keep only validators available for comparison on the next PROPFIND."""
    if len(xml_bytes) > MAX_XML_BYTES:
        raise ValueError(XML_TOO_LARGE)
    try:
        text = xml_bytes.decode("utf-8-sig")
        if "\x00" in text or re.search(r"<!DOCTYPE|<!ENTITY", text, re.IGNORECASE):
            raise ValueError("WebDAV 目录列表 XML 禁止包含 DOCTYPE、ENTITY 或空字符")
        root = ET.fromstring(text)
    except (ET.ParseError, UnicodeDecodeError) as exc:
        raise ValueError("WebDAV 目录列表 XML 格式无效，请使用 UTF-8") from exc
    base_parts = urlsplit(base_url)
    base_prefix = _decoded_path(base_parts.path).rstrip("/")
    entries: dict[str, tuple[str, str]] = {}
    for resp_elem in root.iter():
        if not resp_elem.tag.lower().endswith("response"):
            continue
        href = ""
        etag = ""
        modified = ""
        for child in resp_elem.iter():
            tag = child.tag.lower()
            if tag.endswith("href") and child.text and not href:
                href = child.text.strip()
            elif tag.endswith("getetag") and child.text and not etag:
                etag = child.text.strip().strip('"')
            elif tag.endswith("getlastmodified") and child.text and not modified:
                modified = child.text.strip()
        if not href or any(ord(ch) < 32 or ch in "\\?#" for ch in href):
            continue
        try:
            # urljoin removes literal dot segments, so inspect the original href first.
            _decoded_path(urlsplit(href).path)
            full = urljoin(base_url, href)
            parts = urlsplit(full)
            decoded = _decoded_path(parts.path)
        except ValueError:
            continue
        if parts.scheme != base_parts.scheme or parts.netloc != base_parts.netloc:
            continue
        if not (decoded == base_prefix or decoded.startswith(base_prefix + "/")):
            continue
        name = posixpath.basename(decoded)
        if not parts.path.endswith("/") and name.lower().endswith(".json") and not name.startswith("."):
            entries[full] = (etag, modified)
    return [(url, *validators) for url, validators in entries.items()]


def _pending_entries(
    entries: list[tuple[str, str, str]], seen: dict[str, dict[str, Any]], now: float
) -> list[tuple[str, str, str, int]]:
    pending = []
    for url, etag, modified in entries:
        previous = seen.get(url)
        checked = previous["last_checked_at"] if previous else 0
        failures = 0
        if not previous or (etag, modified) != (previous["etag"], previous["last_modified"]):
            priority = 0
        elif previous["status"] == "failed":
            if now < previous["next_retry_at"]:
                continue
            priority = 1
            failures = previous["fail_count"]
        elif not etag and not modified and now - checked >= NO_VALIDATOR_RECHECK_SEC:
            priority = 2
        else:
            continue
        pending.append((priority, checked, url, etag, modified, failures))
    # Oldest checks first within a tier so large unversioned directories rotate too.
    return [(url, etag, modified, failures) for _, _, url, etag, modified, failures in sorted(pending)]


async def pull_webdav(
    http: Any,
    store: HealthStore,
    *,
    base_url: str,
    username: str,
    password: str,
    tz_name: str = "Asia/Shanghai",
    batch_deadline_sec: float = BATCH_DEADLINE_SEC,
) -> dict[str, Any]:
    deadline = time.monotonic() + batch_deadline_sec
    endpoint = validate_webdav_url(base_url)
    if not username or not password:
        raise ValueError("请先填写 WebDAV 账号和应用专用密码")
    if batch_deadline_sec <= 0:
        raise ValueError("等待上一次 WebDAV 同步超时，请稍后重试")
    run = store.begin_sync()

    async def write(fn, *args, **kwargs):
        worker = asyncio.create_task(asyncio.to_thread(fn, *args, sync_run=run, **kwargs))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            store.cancel_sync(run)
            # Keep the caller's _sync_lock until the thread exits, even on repeated cancellation.
            drained = asyncio.gather(worker, return_exceptions=True)
            while not drained.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(drained)
            raise

    headers = {"Authorization": _basic_auth(username, password)}
    try:
        async with asyncio.timeout(batch_deadline_sec):
            listing = await http.request(
                "PROPFIND",
                endpoint,
                headers={**headers, "Depth": "1"},
                timeout=min(15, batch_deadline_sec),
                connect_timeout=min(5, batch_deadline_sec),
                max_response_bytes=MAX_XML_BYTES,
                follow_redirects=False,
            )
        listing.raise_for_status()
    except (PluginHttpTimeoutError, TimeoutError) as exc:
        raise ValueError("连接 WebDAV 超时，请稍后重试") from exc
    except PluginHttpLimitError as exc:
        raise ValueError(XML_TOO_LARGE) from exc
    except PluginHttpError as exc:
        raise ValueError("无法读取 WebDAV 目录，请检查地址与密码") from exc

    all_entries = _extract_json_entries(listing.content, endpoint)
    seen = await asyncio.to_thread(store.get_webdav_seen)
    pending = _pending_entries(all_entries, seen, time.time())
    imported_files = duplicates = rejected = days_total = sleep_total = workouts_total = 0
    last_error = ""

    for file_url, etag, modified, failures in pending[:MAX_FILES_PER_SYNC]:
        budget = deadline - time.monotonic()
        if budget <= 0:
            break
        try:
            async with asyncio.timeout(budget) as batch_timeout:
                resp = await http.get(
                    file_url,
                    headers=headers,
                    timeout=15,
                    connect_timeout=5,
                    max_response_bytes=MAX_JSON_BYTES,
                    follow_redirects=False,
                )
            resp.raise_for_status()
            counts = await write(
                store.ingest_json, resp.content, source="webdav", tz_name=tz_name,
                webdav_entry=(file_url, etag, modified),
            )
        except (PluginHttpError, TimeoutError, InputError) as exc:
            # The event loop may fire the batch timer just before the monotonic deadline.
            if batch_timeout.expired() or time.monotonic() >= deadline:
                break
            if isinstance(exc, (TimeoutError, PluginHttpTimeoutError)):
                last_error = "WebDAV 文件下载超时"
            elif isinstance(exc, InputError):
                last_error = str(exc)
            else:
                last_error = "WebDAV 文件下载失败，请检查访问权限"
            await write(
                store.mark_webdav_seen, file_url, etag, modified, fail_count=failures + 1
            )
            rejected += 1
            continue
        if counts["duplicate"]:
            duplicates += 1
        else:
            imported_files += 1
            days_total += counts["days"]
            sleep_total += counts["sleep"]
            workouts_total += counts["workouts"]

    return {
        "discovered": len(all_entries),
        "remaining": len(pending) - imported_files - duplicates - rejected,
        "imported_files": imported_files,
        "duplicates": duplicates,
        "rejected": rejected,
        "last_error": last_error,
        "days": days_total,
        "sleep": sleep_total,
        "workouts": workouts_total,
        **await asyncio.to_thread(store.webdav_failure_stats),
    }
