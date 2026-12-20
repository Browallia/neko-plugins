import asyncio
import importlib
import json
import socket
import sqlite3
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import pytest
from conftest import APPLE, enable, new_host
from test_apple_health import hae, shortcut

RELAY = "https://relay.example"
WEBDAV = "https://dav.example/dav/Health/"
PULL_TOKEN = "pull-token-for-tests-only-12345"
PASSWORD = "app-test-password-1234"
IDS = [f"msg:1797552000000:{n:08x}" for n in range(4)]


class MockOutbound:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        status, payload = self.handler(method, url, kwargs)
        return (
            status,
            {},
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
            assert len(panel["status_panel"]["setup_guide"]["steps"]) == 4
            assert PULL_TOKEN not in json.dumps(panel)
            assert all(token not in json.dumps(panel) for token in generated)
            assert "https://relay.example/push" in json.dumps(panel)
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

            class HTTPSConnection:
                def __init__(self, host, port, timeout):
                    assert host == "relay.example" and port == 443

                def request(self, method, path, body, headers):
                    self._create_connection(("relay.example", 443), 2, None)

                def getresponse(self):
                    return type("Redirect", (), {"status": 302})()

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
            assert "坚果云 WebDAV" in panel["status_panel"]["setup_guide"]["title"]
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
            guide = panel["status_panel"]["setup_guide"]
            assert guide["steps"][2]["links"][0]["url"].startswith(
                "https://www.icloud.com/"
            )
            assert not (await host.action(APPLE, "sync_now"))["ok"]
            assert plugin.pull_state["reverse_bark"]["consecutive_failures"] == 1
            assert plugin.pull_state["webdav"]["last_payload_at"]
            healthy = True
            assert (await host.action(APPLE, "test_pull_connection"))["ok"]
            assert (await host.action(APPLE, "sync_now"))["ok"]
            assert plugin.pull_state["reverse_bark"]["consecutive_failures"] == 0
            guide = plugin.get_status_panel()["setup_guide"]
            assert all(step["status"] == "done" for step in guide["steps"])
            assert guide["collapsed_when_ready"]
        finally:
            await host.close()

    asyncio.run(scenario())
