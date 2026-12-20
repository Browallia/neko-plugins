import asyncio
import importlib
import json
import socket
import sqlite3
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from http.client import HTTPException, HTTPMessage, HTTPResponse
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

import pytest
from conftest import APPLE, enable, new_host
from test_apple_health import hae, shortcut

from backend.plugins.manager import PluginError

RELAY = "https://relay.example"
WEBDAV = "https://dav.example/dav/Health/"
PULL_TOKEN = "pull-token-for-tests-only-12345"
PASSWORD = "app-test-password-1234"
IDS = [f"msg:1797552000000:{n:08x}" for n in range(4)]


class MockOutbound:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.headers = HTTPMessage()

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        status, payload = self.handler(method, url, kwargs)
        return (
            status,
            self.headers,
            payload if isinstance(payload, bytes) else json.dumps(payload).encode(),
        )


def plugin_module(plugin, name):
    return importlib.import_module(plugin.__module__.rpartition(".")[0] + "." + name)


def test_relay_retry_duplicate_poison_and_credential_isolation(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE, kind="registry")
            items = [
                {"id": IDS[0], "format": "simple", "payload": shortcut()},
                {"id": IDS[1], "format": "hae", "payload": hae()},
                {"id": IDS[2], "format": "auto", "payload": None},
            ]
            acks = []

            def respond(method, url, request):
                assert request["headers"]["Authorization"] == f"Bearer {PULL_TOKEN}"
                path = urlsplit(url).path
                if path == "/health":
                    return 200, {
                        "ok": True,
                        "version": "1",
                        "service": "neko-health-relay",
                    }
                if path == "/pull":
                    return 200, {"ok": True, "items": items, "has_more": False}
                assert method == "POST" and path == "/ack"
                ids = json.loads(request["body"])["ids"]
                acks.append(ids)
                with plugin.store.connect() as db:
                    durable = {
                        row[0]
                        for row in db.execute("SELECT item_key FROM remote_cursors")
                    }
                assert set(ids) <= durable
                return 200, {"ok": True, "deleted": len(ids)}

            plugin.pull_client = MockOutbound(respond)
            await host.configure(
                APPLE,
                {
                    "relay_base_url": RELAY,
                    "relay_pull_token": PULL_TOKEN,
                    "pull_interval_minutes": 0,
                },
                [],
            )
            result = await host.action(APPLE, "generate_relay_tokens")
            generated = [item["value"] for item in result["data"]["copy_items"]]
            assert len(set(generated)) == 2 and all(
                len(token) >= 43 for token in generated
            )
            assert (await host.action(APPLE, "test_pull_connection"))["ok"]
            write = plugin.store.ingest_remote

            def fail_one(source, item, *args):
                if item == IDS[1]:
                    raise sqlite3.OperationalError("private driver detail")
                return write(source, item, *args)

            monkeypatch.setattr(plugin.store, "ingest_remote", fail_one)
            result = await host.action(APPLE, "sync_now")
            assert not result["ok"] and "private driver detail" not in str(result)
            assert acks == [[IDS[0], IDS[2]]]
            monkeypatch.setattr(plugin.store, "ingest_remote", write)
            assert (await host.action(APPLE, "sync_now"))["ok"]
            assert acks[-1] == IDS[:3]
            assert (await host.action(APPLE, "sync_now"))["ok"]
            assert acks[-1] == IDS[:3]
            with plugin.store.connect() as db:
                assert [
                    row[0]
                    for row in db.execute(
                        "SELECT status FROM ingest_batches ORDER BY id"
                    )
                ] == ["ok", "error", "ok"]
            panel = host.public(host.get(APPLE))
            assert "setup_guide" not in panel["status_panel"]
            assert PULL_TOKEN not in json.dumps(panel)
            assert all(token not in json.dumps(panel) for token in generated)
            assert [check["id"] for check in panel["status_panel"]["checklist"]] == [
                "reverse_bark"
            ]
        finally:
            await host.close()

    asyncio.run(scenario())


def dav_response(href, *, etag='"v1"', length=100, collection=False):
    return f"""<d:response><d:href>{escape(href)}</d:href><d:propstat><d:prop>
      <d:resourcetype>{"<d:collection/>" if collection else ""}</d:resourcetype>
      <d:getetag>{escape(etag)}</d:getetag><d:getcontentlength>{length}</d:getcontentlength>
      </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"""


def listing(*entries):
    return (
        '<d:multistatus xmlns:d="DAV:">' + "".join(entries) + "</d:multistatus>"
    ).encode()


def test_webdav_incremental_and_conditional_archive(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            etag, steps, move_status = '"v1"', 1000, 412

            def respond(method, url, request):
                assert request["headers"]["Authorization"].startswith("Basic ")
                if method == "PROPFIND":
                    assert request["headers"]["Depth"] == "1"
                    return 207, listing(
                        dav_response("/dav/Health/", collection=True),
                        dav_response("processed/", collection=True),
                        dav_response("a%20b.json", etag=etag),
                        dav_response("note.txt"),
                        dav_response("large.json", length=10_000_000),
                    )
                if method == "GET":
                    assert url == WEBDAV + "a%20b.json"
                    assert request["headers"]["If-Match"] == etag
                    return 200, shortcut(steps=steps)
                if method == "MKCOL":
                    assert url == WEBDAV + "processed/"
                    return 405, {}
                assert method == "MOVE"
                assert (
                    request["headers"]["Destination"] == WEBDAV + "processed/a%20b.json"
                )
                assert request["headers"]["If-Match"] == etag
                return move_status, {}

            client = MockOutbound(respond)
            plugin.pull_client = client
            await host.configure(
                APPLE,
                {
                    "sync_mode": "webdav",
                    "webdav_url": WEBDAV,
                    "webdav_username": "tester@example.com",
                    "webdav_password": PASSWORD,
                    "pull_interval_minutes": 0,
                },
                [],
            )
            assert (await host.action(APPLE, "test_pull_connection"))["ok"]
            assert (await host.action(APPLE, "sync_now"))["ok"]
            assert (await host.action(APPLE, "sync_now"))["ok"]
            assert [method for method, *_ in client.calls] == [
                "PROPFIND",
                "PROPFIND",
                "GET",
                "PROPFIND",
            ]
            await host.configure(APPLE, {"webdav_post_sync_policy": "archive"}, [])
            etag, steps = '"v2"', 8000
            assert not (await host.action(APPLE, "sync_now"))["ok"]
            move_status = 201
            assert (await host.action(APPLE, "sync_now"))["ok"]
            assert [method for method, *_ in client.calls].count("GET") == 2
            with plugin.store.connect() as db:
                assert (
                    db.execute("SELECT steps FROM daily_metrics").fetchone()[0] == 8000
                )
                assert (
                    db.execute("SELECT archived FROM remote_cursors").fetchone()[0] == 1
                )
            assert PASSWORD not in json.dumps(host.public(host.get(APPLE)))
        finally:
            await host.close()

    asyncio.run(scenario())


def test_outbound_pins_addresses_rejects_redirects_and_unsafe_dav(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            module = plugin_module(await enable(host, APPLE), "pullers")
            for bad in (
                "http://dav.example",
                "https://u:p@dav.example",
                "https://dav.example/a%2fb",
                "https://dav.example/../x",
                "https://dav.example/#",
            ):
                with pytest.raises(module.PullError):
                    module.https_endpoint(bad)

            async def resolve(*args, **kwargs):
                return [(0, 0, 0, "", (ip, 443)) for ip in addresses]

            addresses = ["1.1.1.1", "169.254.169.254"]
            monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
            client = module.SafeOutboundClient()
            with pytest.raises(module.PullError, match="公网地址"):
                await client.request("GET", RELAY)

            addresses.pop()
            connections = []

            def connect(address, timeout, source):
                connections.append(address)
                return SimpleNamespace(settimeout=lambda _: None)

            class HTTPSConnection:
                def __init__(self, host, port, timeout):
                    assert host == "relay.example" and port == 443

                def connect(self):
                    self.sock = self._create_connection(("relay.example", 443), 2, None)

                def request(self, method, path, body, headers):
                    pass

                def getresponse(self):
                    return SimpleNamespace(status=302, close=lambda: None)

                def close(self):
                    pass

            monkeypatch.setattr(socket, "create_connection", connect)
            monkeypatch.setattr(module.http.client, "HTTPSConnection", HTTPSConnection)
            with pytest.raises(module.PullError, match="重定向"):
                await client.request("GET", RELAY)
            assert connections == [("1.1.1.1", 443)]

            for raw in (
                b'<!DOCTYPE x [<!ENTITY e "data">]><x>&e;</x>',
                listing(dav_response("https://other.example/dav/Health/a.json")),
                listing(dav_response("/dav/Other/a.json")),
                listing(dav_response("/dav/Health/%2e%2e/Health/a.json")),
                listing(dav_response("/dav/Health/a%2Fb.json")),
            ):
                mock = MockOutbound(lambda *_, raw=raw: (207, raw))
                dav = module.WebDAVPuller(mock, WEBDAV, "user", PASSWORD)
                with pytest.raises(module.PullError):
                    await dav.list_files()
                assert len(mock.calls) == 1
        finally:
            await host.close()

    asyncio.run(scenario())


def test_scheduler_single_flight_and_switch_to_manual(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            entered = asyncio.Event()

            class BlockingOutbound:
                async def request(self, *_args, **_kwargs):
                    entered.set()
                    await asyncio.Future()

            plugin.pull_client = BlockingOutbound()
            await host.configure(
                APPLE, {"relay_base_url": RELAY, "relay_pull_token": PULL_TOKEN}, []
            )
            await asyncio.wait_for(entered.wait(), 1)
            task = plugin.pull_task
            assert not (await host.action(APPLE, "sync_now"))["ok"]
            assert not (await host.action(APPLE, "test_pull_connection"))["ok"]
            panel = await host.configure(
                APPLE, {"sync_mode": "webdav", "pull_interval_minutes": 0}, []
            )
            assert task.cancelled() and plugin.pull_task is None
            assert [check["id"] for check in panel["status_panel"]["checklist"]] == [
                "webdav"
            ]
            assert set(panel["missing"]) == {
                "webdav_url",
                "webdav_username",
                "webdav_password",
            }
        finally:
            await host.close()

    asyncio.run(scenario())


def test_dual_pull_continues_after_one_source_fails(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            healthy = False

            def respond(method, url, request):
                if url.startswith(RELAY):
                    if not healthy:
                        return 503, {}
                    if url.endswith("/health"):
                        return 200, {
                            "ok": True,
                            "version": "1",
                            "service": "neko-health-relay",
                        }
                    if method == "GET":
                        return 200, {
                            "ok": True,
                            "has_more": False,
                            "items": [
                                {
                                    "id": IDS[0],
                                    "format": "simple",
                                    "payload": shortcut(steps=8000),
                                }
                            ],
                        }
                    return 200, {"ok": True, "deleted": 1}
                if method == "PROPFIND":
                    return 207, listing(dav_response("a.json"))
                return 200, shortcut(steps=4000)

            plugin.pull_client = MockOutbound(respond)
            panel = await host.configure(
                APPLE,
                {
                    "sync_mode": "dual_pull",
                    "pull_interval_minutes": 0,
                    "relay_base_url": RELAY,
                    "relay_pull_token": PULL_TOKEN,
                    "webdav_url": WEBDAV,
                    "webdav_username": "user",
                    "webdav_password": PASSWORD,
                    "shortcut_install_url": "https://www.icloud.com/shortcuts/"
                    + "a" * 32,
                },
                [],
            )
            assert panel["missing"] == []
            assert "setup_guide" not in panel["status_panel"]
            assert not (await host.action(APPLE, "sync_now"))["ok"]
            assert plugin.pull_state["reverse_bark"]["consecutive_failures"] == 1
            assert plugin.pull_state["webdav"]["last_payload_at"]
            healthy = True
            assert (await host.action(APPLE, "test_pull_connection"))["ok"]
            assert (await host.action(APPLE, "sync_now"))["ok"]
            assert plugin.pull_state["reverse_bark"]["consecutive_failures"] == 0
            assert all(
                check["status"] == "pass"
                for check in plugin.get_status_panel()["checklist"]
            )
        finally:
            await host.close()

    asyncio.run(scenario())


def test_relay_retries_failed_messages_on_later_pages_and_checks_ack(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            sync = plugin_module(plugin, "sync")
            payload = {"text": "😀" * 524285 + "a"}
            assert len(sync.relay_payload({"payload": payload})) == sync.MAX_PAYLOAD
            assert len(
                sync.relay_payload({"payload": {"text": payload["text"] + "字"}})
            ) == (sync.MAX_PAYLOAD + 3)
            pages = []
            acks = []
            bad_ack = False

            def respond(method, url, request):
                if method == "GET":
                    cursor = parse_qs(urlsplit(url).query).get("cursor", [""])[0]
                    pages.append(cursor)
                    keys = IDS[:2] if not cursor else [IDS[0], IDS[0], IDS[1], IDS[2]]
                    return 200, {
                        "ok": True,
                        "has_more": not cursor,
                        "cursor": "next" if not cursor else "",
                        "items": [{"id": key, "payload": shortcut()} for key in keys],
                    }
                ids = json.loads(request["body"])["ids"]
                acks.append(ids)
                with plugin.store.connect() as db:
                    durable = {
                        row[0]
                        for row in db.execute("SELECT item_key FROM remote_cursors")
                    }
                assert set(ids) <= durable
                return 200, {"ok": True, "deleted": len(ids) - bad_ack}

            plugin.pull_client = MockOutbound(respond)
            await host.configure(
                APPLE,
                {
                    "relay_base_url": RELAY,
                    "relay_pull_token": PULL_TOKEN,
                    "pull_interval_minutes": 0,
                },
                [],
            )
            write = plugin.store.ingest_remote
            attempts = []

            def fail_once(source, item, *args):
                attempts.append(item)
                if attempts == [IDS[0]]:
                    raise sqlite3.OperationalError("busy")
                return write(source, item, *args)

            monkeypatch.setattr(plugin.store, "ingest_remote", fail_once)
            result = await host.action(APPLE, "sync_now")
            assert result["ok"], result
            assert pages == ["", "next"]
            assert acks == [[IDS[1]], IDS[:3]]
            assert attempts == [IDS[0], IDS[1], IDS[0], IDS[2]]

            bad_ack = True
            result = await host.action(APPLE, "sync_now")
            assert not result["ok"]
            assert "未确认删除全部" in str(result)
            assert attempts == [IDS[0], IDS[1], IDS[0], IDS[2]]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_webdav_etag_case_quotes_and_weak_archive(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            module = plugin_module(plugin, "pullers")
            listed = ' w/"RevA" '
            actual = ' W/"RevA"\t'
            reads = []

            def respond(method, url, request):
                if method == "PROPFIND":
                    return 207, listing(dav_response("a%2Ejson", etag=listed))
                assert method == "GET"
                assert url == WEBDAV + "a.json"
                reads.append(request["headers"].get("If-Match"))
                client.headers = HTTPMessage()
                client.headers["eTAG"] = actual
                return 200, shortcut()

            client = MockOutbound(respond)
            plugin.pull_client = client
            await host.configure(
                APPLE,
                {
                    "sync_mode": "webdav",
                    "webdav_url": WEBDAV,
                    "webdav_username": "user",
                    "webdav_password": PASSWORD,
                    "pull_interval_minutes": 0,
                    "webdav_post_sync_policy": "archive",
                },
                [],
            )
            result = await host.action(APPLE, "sync_now")
            assert not result["ok"] and "已保留原文件" in str(result)
            assert reads == [None]
            assert [call[0] for call in client.calls] == ["PROPFIND", "GET"]
            with plugin.store.connect() as db:
                assert db.execute(
                    "SELECT item_key, etag, archived FROM remote_cursors"
                ).fetchone()[:] == (
                    "a.json",
                    'W/"RevA"',
                    0,
                )

            listed = '"RevA"'
            puller = module.WebDAVPuller(client, WEBDAV, "user", PASSWORD)
            (file,) = await puller.list_files()
            for actual in ('"reva"', 'W/"RevA"', "RevA"):
                with pytest.raises(module.PullError, match="已变化"):
                    await puller.read(file)
                assert client.headers["ETag"] == actual
            actual = ' "RevA" '
            assert json.loads(await puller.read(file)) == shortcut()
            assert reads[1:] == ['"RevA"'] * 4

            client.handler = lambda *_: (
                207,
                listing(
                    dav_response("a.json"),
                    dav_response("a%2Ejson"),
                    dav_response("A.json"),
                ),
            )
            assert [file.name for file in await puller.list_files()] == [
                "A.json",
                "a.json",
            ]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_outbound_timeouts_shrink_even_when_response_detaches_socket(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            module = plugin_module(await enable(host, APPLE), "pullers")
            clock = [0]
            timeouts = []
            closed = []

            class Reply:
                status = 200
                headers = {}
                getheader = headers.get

                def read1(self, limit):
                    clock[0] += 1
                    return b"x" if clock[0] == 4 else b""

                def close(self):
                    closed.append("response")

            class Connection:
                def __init__(self, *args, **kwargs):
                    self.sock = None

                def connect(self):
                    self.sock = SimpleNamespace(settimeout=timeouts.append)

                def request(self, *args):
                    clock[0] = 1

                def getresponse(self):
                    self.sock = None
                    clock[0] = 3
                    return Reply()

                def close(self):
                    closed.append("connection")

            monkeypatch.setattr(
                module, "time", SimpleNamespace(monotonic=lambda: clock[0])
            )
            monkeypatch.setattr(module.http.client, "HTTPSConnection", Connection)
            exchange = module.SafeOutboundClient.exchange
            args = ("GET", urlsplit(RELAY), 443, [], None, None, 100)
            assert exchange(*args, 7) == (200, {}, b"x")
            assert timeouts == [7, 6, 4, 3]
            assert closed == ["response", "connection"]
            clock[0] = 0
            with pytest.raises(TimeoutError):
                exchange(*args, 4)
            assert timeouts[-3:] == [4, 3, 1]
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("slow_part", ["headers", "chunk"])
def test_outbound_deadline_interrupts_socket_reads(root, monkeypatch, slow_part):
    async def scenario():
        host = await new_host(root)
        try:
            module = plugin_module(await enable(host, APPLE), "pullers")
            client, server = socket.socketpair()
            with client, server:
                stop = Event()
                started = Event()

                def trickle():
                    with suppress(OSError):
                        for byte in wire:
                            server.sendall(bytes([byte]))
                            if stop.wait(0.03):
                                break

                class Connection:
                    def __init__(self, *args, **kwargs):
                        self.sock = client

                    def connect(self):
                        pass

                    def request(self, *args):
                        if slow_part == "chunk":
                            server.sendall(
                                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                            )
                        started.set()

                    def getresponse(self):
                        response = HTTPResponse(client)
                        try:
                            response.begin()
                        except Exception:
                            response.close()
                            raise
                        return response

                    def close(self):
                        pass

                wire = (
                    b"HTTP/1.1 200 OK\r\nX-Slow: " + b"x" * 100 + b"\r\n\r\n"
                    if slow_part == "headers"
                    else b"1;" + b"x" * 100 + b"\r\na\r\n0\r\n\r\n"
                )
                monkeypatch.setattr(module.http.client, "HTTPSConnection", Connection)
                writer = Thread(
                    target=lambda: started.wait(1) and trickle(), daemon=True
                )
                writer.start()
                try:
                    start = time.monotonic()
                    with pytest.raises((OSError, HTTPException)):
                        module.SafeOutboundClient.exchange(
                            "GET",
                            urlsplit(RELAY),
                            443,
                            [],
                            None,
                            None,
                            100,
                            start + 0.3,
                        )
                    assert time.monotonic() - start < 1.5
                finally:
                    stop.set()
                    writer.join()
        finally:
            await host.close()

    asyncio.run(scenario())


def test_pull_credentials_and_status_snapshot(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            package = host.get(APPLE)
            schema = package.schema["properties"]
            assert schema["relay_pull_token"]["pattern"] == "^[A-Za-z0-9_-]{24,128}$"
            for field, invalid in {
                "relay_pull_token": [
                    "Bearer " + PULL_TOKEN,
                    PULL_TOKEN + "\n",
                    " " + PULL_TOKEN,
                ],
                "webdav_username": [" \u00a0", "user:name", "user\r\n", "\x85user"],
                "webdav_password": [
                    PASSWORD + "\r\n",
                    "foo\x00" + PASSWORD,
                    "\x85" + PASSWORD,
                ],
            }.items():
                for value in invalid:
                    with pytest.raises(PluginError, match="不符合 Schema"):
                        await host.configure(APPLE, {field: value}, [])
            await host.configure(
                APPLE,
                {
                    "sync_mode": "webdav",
                    "webdav_url": WEBDAV,
                    "webdav_username": "user",
                    "webdav_password": PASSWORD,
                    "pull_interval_minutes": 0,
                },
                [],
            )
            for cfg, password in [
                ({"webdav_username": " "}, PASSWORD),
                ({}, PASSWORD + "\r"),
            ]:
                config = dict(plugin.ctx.config) | cfg
                with pytest.raises(ValueError):
                    plugin.validate_config(config | {"webdav_password": password})
                original = plugin.ctx.config, plugin.ctx.secrets
                try:
                    plugin.ctx.config = config
                    plugin.ctx.secrets = {"webdav_password": password}
                    assert plugin.pull_ready() == {"webdav": False}
                finally:
                    plugin.ctx.config, plugin.ctx.secrets = original
            assert plugin.pull_ready() == {"webdav": True}
            plugin.pull_state["webdav"] = {"last_error": "previous"}
            snapshot = (await plugin.invoke_tool("health_sync_status", {}))["pullers"]
            plugin.pull_state["webdav"]["last_error"] = "new"
            plugin.pull_state["reverse_bark"] = {}
            assert snapshot == {"webdav": {"last_error": "previous"}}
        finally:
            await host.close()

    asyncio.run(scenario())


def test_trim_remote_keeps_live_relay_ids_and_latest_5000_dav_cursors(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            now = datetime.now(UTC)
            relay, dav = "reverse_bark:test", "webdav:test"
            with plugin.store.connect(write=True) as db:
                db.executemany(
                    "INSERT INTO remote_cursors VALUES (?, ?, '', '', '', 'ok', 0, ?)",
                    [
                        (
                            relay,
                            "expired",
                            (now - timedelta(days=8, minutes=1)).isoformat(),
                        ),
                        (
                            relay,
                            "live",
                            (
                                now - timedelta(days=8) + timedelta(minutes=1)
                            ).isoformat(),
                        ),
                        *((dav, str(index), now.isoformat()) for index in range(5001)),
                    ],
                )
            plugin.store.trim_remote(relay)
            assert set(plugin.store.remote_cursors(relay)) == {"live"}
            assert len(plugin.store.remote_cursors(dav)) == 5001
            plugin.store.trim_remote(dav)
            assert set(plugin.store.remote_cursors(dav)) == {
                str(index) for index in range(1, 5001)
            }
        finally:
            await host.close()

    asyncio.run(scenario())
