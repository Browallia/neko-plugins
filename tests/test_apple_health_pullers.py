import asyncio
import importlib
import json
import socket
import time
from contextlib import suppress
from datetime import UTC, datetime
from http.client import HTTPException, HTTPMessage, HTTPResponse
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import pytest
from conftest import APPLE, enable, new_host
from test_apple_health import shortcut

from backend.plugins.manager import PluginError

WEBDAV = "https://dav.example/dav/Health/"
PASSWORD = "app-test-password-1234"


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
            panel = plugin.get_status_panel()
            assert panel["alerts"][0]["tone"] == "error"
            assert "连续失败 1" in panel["checklist"][0]["detail"]
            failed_state = plugin.pull_state["webdav"].copy()
            assert (await host.action(APPLE, "test_pull_connection"))["ok"]
            state = plugin.pull_state["webdav"]
            assert state["last_error"] == state["last_test_error"] == ""
            assert state["consecutive_failures"] == 0
            assert state["last_attempt_at"] == failed_state["last_attempt_at"]
            panel = plugin.get_status_panel()
            assert panel["alerts"] == []
            assert "连续失败 0" in panel["checklist"][0]["detail"]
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
                await client.request("GET", WEBDAV)

            addresses.pop()
            connections = []

            def connect(address, timeout, source):
                connections.append(address)
                return SimpleNamespace(settimeout=lambda _: None)

            class HTTPSConnection:
                def __init__(self, host, port, timeout):
                    assert host == "dav.example" and port == 443

                def connect(self):
                    self.sock = self._create_connection(("dav.example", 443), 2, None)

                def request(self, method, path, body, headers):
                    pass

                def getresponse(self):
                    return SimpleNamespace(status=302, close=lambda: None)

                def close(self):
                    pass

            monkeypatch.setattr(socket, "create_connection", connect)
            monkeypatch.setattr(module.http.client, "HTTPSConnection", HTTPSConnection)
            with pytest.raises(module.PullError, match="重定向"):
                await client.request("GET", WEBDAV)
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
                APPLE,
                {
                    "webdav_url": WEBDAV,
                    "webdav_username": "user",
                    "webdav_password": PASSWORD,
                },
                [],
            )
            await asyncio.wait_for(entered.wait(), 1)
            task = plugin.pull_task
            assert not (await host.action(APPLE, "sync_now"))["ok"]
            assert not (await host.action(APPLE, "test_pull_connection"))["ok"]
            panel = await host.configure(
                APPLE, {"pull_interval_minutes": 0}, []
            )
            assert task.cancelled() and plugin.pull_task is None
            assert [check["id"] for check in panel["status_panel"]["checklist"]] == [
                "webdav"
            ]
            assert not panel["missing"]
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
            args = ("GET", urlsplit(WEBDAV), 443, [], None, None, 100)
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
                            urlsplit(WEBDAV),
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
            for field, invalid in {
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
                    assert not plugin.pull_ready()
                finally:
                    plugin.ctx.config, plugin.ctx.secrets = original
            assert plugin.pull_ready()
            plugin.pull_state["webdav"] = {"last_error": "previous"}
            snapshot = (await plugin.invoke_tool("health_sync_status", {}))["pullers"]
            plugin.pull_state["webdav"]["last_error"] = "new"
            assert snapshot == {"webdav": {"last_error": "previous"}}
        finally:
            await host.close()

    asyncio.run(scenario())


def test_unrecognized_runtime_mode_uses_webdav(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            await host.configure(
                APPLE,
                {
                    "webdav_url": WEBDAV,
                    "webdav_username": "user",
                    "webdav_password": PASSWORD,
                    "pull_interval_minutes": 0,
                },
                [],
            )
            plugin.ctx.config = dict(plugin.ctx.config) | {"sync_mode": "legacy"}
            client = MockOutbound(lambda *_: (207, listing()))
            plugin.pull_client = client
            assert plugin.sync_mode == "webdav"
            assert (await host.action(APPLE, "test_pull_connection"))["ok"]
            assert [(method, url) for method, url, _ in client.calls] == [
                ("PROPFIND", WEBDAV)
            ]
            assert plugin.get_status_panel()["checklist"][0]["id"] == "webdav"
        finally:
            await host.close()

    asyncio.run(scenario())


def test_trim_remote_keeps_latest_5000_dav_cursors(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            stamp = datetime.now(UTC).isoformat()
            dav, other = "webdav:test", "webdav:other"
            with plugin.store.connect(write=True) as db:
                db.executemany(
                    "INSERT INTO remote_cursors VALUES (?, ?, '', '', '', 'ok', 0, ?)",
                    ((dav, str(index), stamp) for index in range(5001)),
                )
                db.execute(
                    "INSERT INTO remote_cursors VALUES (?, ?, '', '', '', 'ok', 0, ?)",
                    (other, "keep", stamp),
                )
            plugin.store.trim_remote(dav)
            assert set(plugin.store.remote_cursors(dav)) == {
                str(index) for index in range(1, 5001)
            }
            assert set(plugin.store.remote_cursors(other)) == {"keep"}
        finally:
            await host.close()

    asyncio.run(scenario())
