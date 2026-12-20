"""Durable pull processing shared by scheduled and manual sync."""

import asyncio
import hashlib
import json
import sqlite3
from threading import Event

from .adapters import parse_payload
from .pullers import MAX_PAYLOAD, PullError

MAX_PULL_PAGES = 5
MAX_WEBDAV_FILES = 30


async def persist(store, source, item, raw, format_name, zone, etag="", modified=""):
    cancelled = Event()

    def write():
        batch = None
        if raw and len(raw) <= MAX_PAYLOAD and format_name in ("auto", "simple", "hae"):
            try:
                batch = parse_payload(json.loads(raw), format_name, zone)
            except (ValueError, RecursionError, OverflowError):
                pass
        return store.ingest_remote(
            source,
            item,
            etag,
            modified,
            hashlib.sha256(raw).hexdigest(),
            batch,
            cancelled,
        )

    try:
        return await asyncio.to_thread(write)
    finally:
        cancelled.set()


def relay_payload(item):
    try:
        return json.dumps(
            item.get("payload"),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (ValueError, RecursionError):
        return b""


async def sync_relay(puller, store, source, zone, report):
    cursor = ""
    durable = set()
    failed = set()
    try:
        for _ in range(MAX_PULL_PAGES):
            items, more, next_cursor = await puller.pull(cursor)
            ids = []
            for key, item in {item["id"]: item for item in items}.items():
                if key not in durable:
                    try:
                        previous = await asyncio.to_thread(
                            store.remote_cursor, source, key
                        )
                        if not previous:
                            status = await persist(
                                store,
                                source,
                                key,
                                relay_payload(item),
                                item.get("format", "auto"),
                                zone,
                            )
                            report.record(status)
                    except sqlite3.Error:
                        failed.add(key)
                        continue
                    failed.discard(key)
                    durable.add(key)
                ids.append(key)
            await puller.ack(ids)
            if not more or next_cursor == cursor:
                break
            cursor = next_cursor
    finally:
        if failed:
            report.warn("本地数据库写入失败，未确认该中继消息")


async def sync_webdav(puller, store, source, zone, archive, report, position):
    files = await puller.list_files()
    files = [file for file in files if file.name > position] + [
        file for file in files if file.name <= position
    ]
    processed = 0
    archive_ready = None
    # Read cursor metadata together to avoid one connection per listed file.
    cursors = await asyncio.to_thread(store.remote_cursors, source)
    for file in files:
        previous = cursors.get(file.name, {})
        etag, modified = file.etag, file.modified
        unchanged = bool(
            etag
            and etag == previous.get("etag")
            or not etag
            and modified
            and modified == previous.get("last_modified")
        )
        archive_pending = (
            archive
            and previous.get("status") in {"ok", "duplicate"}
            and not previous.get("archived")
        )
        if unchanged and not archive_pending:
            continue
        if processed == MAX_WEBDAV_FILES:
            break
        processed += 1
        report.position = file.name
        try:
            if unchanged:
                status = previous["status"]
            else:
                raw = await puller.read(file)
                status = await persist(
                    store, source, file.name, raw, "auto", zone, etag, modified
                )
                report.record(status)
            if archive and status in {"ok", "duplicate"}:
                if not file.etag.startswith('"'):
                    report.warn("远端未提供强 ETag，已保留原文件")
                    continue
                if archive_ready is None:
                    try:
                        await puller.prepare_archive()
                    except PullError:
                        archive_ready = False
                        report.warn("无法创建 WebDAV processed/ 目录，已保留原文件")
                    else:
                        archive_ready = True
                if archive_ready:
                    await puller.archive(file)
                    await asyncio.to_thread(store.mark_archived, source, file.name)
        except PullError as exc:
            report.warn(str(exc))
        except sqlite3.Error:
            report.warn("本地数据库写入失败，文件将在下次重新检查")
