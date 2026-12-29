import asyncio
import importlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from xml.sax.saxutils import escape

import httpx
import pytest
from conftest import APPLE, enable, mock_outbound, new_host
from test_apple_health import shortcut

from backend.plugins.manager import PluginError

WEBDAV = "https://dav.jianguoyun.com/dav/Health/"
PASSWORD = "app-test-password-1234"


class MockOutbound:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.headers = httpx.Headers()

    @asynccontextmanager
    async def stream(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        status, payload = self.handler(method, url, kwargs)
        content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

        class Response:
            status_code = status
            headers = self.headers

            async def aread(self, *, max_bytes):
                assert len(content) <= max_bytes
                return content

        yield Response()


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


def test_webdav_incremental_and_conditional_archive(root, monkeypatch):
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
            plugin.ctx.http = client
            invalidations = []

            def invalidate():
                with plugin.store.connect() as db:
                    invalidations.append(
                        db.execute("SELECT steps FROM daily_metrics").fetchone()[0]
                    )

            monkeypatch.setattr(
                plugin.ctx, "invalidate_digest_cache", invalidate, raising=False
            )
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
            assert not invalidations
            assert (await host.action(APPLE, "sync_now"))["ok"]
            assert (await host.action(APPLE, "sync_now"))["ok"]
            assert invalidations == [1000]
            assert [method for method, *_ in client.calls] == [
                "PROPFIND",
                "PROPFIND",
                "GET",
                "PROPFIND",
            ]
            await host.configure(APPLE, {"webdav_post_sync_policy": "archive"}, [])
            etag, steps = '"v2"', 8000
            assert not (await plugin.run_pull()).ok
            assert invalidations == [1000, 8000]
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
            assert invalidations == [1000, 8000]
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


def test_managed_outbound_rejects_mixed_dns_redirects_and_unsafe_dav(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            module = plugin_module(plugin, "pullers")
            for bad in (
                "http://dav.jianguoyun.com",
                "https://u:p@dav.jianguoyun.com",
                "https://dav.jianguoyun.com/a%2fb",
                "https://dav.jianguoyun.com/../x",
                "https://dav.jianguoyun.com/#",
            ):
                with pytest.raises(module.PullError):
                    module.https_endpoint(bad)

            def redirect(request):
                requests.append(request)
                return httpx.Response(302, headers={"Location": "https://other.example"})

            addresses = ["1.1.1.1", "169.254.169.254"]
            requests = []
            mock_outbound(monkeypatch, plugin.ctx.http, redirect, dns={"dav.jianguoyun.com": addresses})
            puller = module.WebDAVPuller(plugin.ctx.http, WEBDAV, "user", PASSWORD)
            with pytest.raises(module.PullError, match="公网 HTTPS"):
                await puller.list_files()
            assert not requests

            addresses.pop()
            with pytest.raises(module.PullError, match="重定向"):
                await puller.list_files()
            assert [str(request.url) for request in requests] == [WEBDAV]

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
                @asynccontextmanager
                async def stream(self, *_args, **_kwargs):
                    entered.set()
                    await asyncio.Future()
                    yield

            plugin.ctx.http = BlockingOutbound()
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
                client.headers = httpx.Headers()
                client.headers["eTAG"] = actual
                return 200, shortcut()

            client = MockOutbound(respond)
            plugin.ctx.http = client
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


@pytest.mark.parametrize("content_length", [True, False])
def test_webdav_managed_response_limit(root, monkeypatch, content_length):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            module = plugin_module(plugin, "pullers")
            closed = asyncio.Event()

            class Oversized(httpx.AsyncByteStream):
                async def __aiter__(self):
                    assert not content_length, "oversized Content-Length must fail before reading"
                    yield b"x" * module.MAX_PAYLOAD
                    yield b"x"

                async def aclose(self):
                    closed.set()

            headers = {"Content-Length": str(module.MAX_PAYLOAD + 1)} if content_length else {}
            mock_outbound(
                monkeypatch, plugin.ctx.http,
                lambda _: httpx.Response(207, headers=headers, stream=Oversized()),
                dns={"dav.jianguoyun.com": ["1.1.1.1"]},
            )
            puller = module.WebDAVPuller(plugin.ctx.http, WEBDAV, "user", PASSWORD)
            with pytest.raises(module.PullError, match="超过大小限制"):
                await puller.list_files()
            assert closed.is_set()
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
            plugin.ctx.http = client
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


def test_legacy_sync_upgrade_keeps_local_tools_and_allows_mode_changes(root):
    async def scenario():
        host = await new_host(root)
        try:
            await enable(host, APPLE)
            await host.configure(
                APPLE, {"webdav_username": "user", "webdav_password": PASSWORD}, []
            )
            path = host.config_path(APPLE)
            saved = json.loads(path.read_text())
            saved.update(
                webdav_url="https://legacy.example/dav/",
                import_path="~/legacy.zip",
                public_base_url="https://legacy.example:8443",
                pull_interval_minutes=15,
            )
            path.write_text(json.dumps(saved))
            await host.reload(APPLE)
            package = host.get(APPLE)
            assert not package.broken
            plugin = package.instance
            assert not plugin.pull_ready() and plugin.pull_task is None
            assert "直连推送" in plugin.pull_state["webdav"]["last_error"]
            assert (await plugin.invoke_tool("health_sync_status", {}))["ok"]
            assert not (await plugin.import_local_export()).ok
            assert plugin.import_task is None
            await host.configure(APPLE, {"pull_interval_minutes": 0}, [])
            await host.configure(APPLE, {"sync_mode": "webhook"}, [])
            assert "access_url" not in plugin.get_status_panel()
            await host.configure(
                APPLE, {"public_base_url": "https://health.example"}, []
            )
            assert "access_url" in plugin.get_status_panel()
            await host.configure(
                APPLE,
                {
                    "sync_mode": "webdav",
                    "webdav_url": WEBDAV,
                    "public_base_url": "https://legacy.example:8443",
                },
                [],
            )
            assert plugin.pull_ready() and not plugin.pull_state
            with pytest.raises(PluginError):
                await host.configure(
                    APPLE, {"webdav_url": "https://other.example/"}, []
                )
        finally:
            await host.close()

    asyncio.run(scenario())
