"""Offline webhook delivery through the real host manager and delivery gate."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from conftest import enable, mock_outbound, new_host

from backend.core import delivery_gate, events, storage
from backend.plugins.manifest import matches_config
from backend.plugins.models import PluginError
from backend.plugins.outbound_http import PRIVATE
from neko_plugin_sdk import NotificationMessage

NOTIFY = "neko-plugin-webhook-notify"
FEISHU = "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook"
DINGTALK = "https://oapi.dingtalk.com/robot/send?access_token=example"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=example"
NOW = datetime(2026, 12, 18, 12, tzinfo=UTC)
INVALID_URL_REPLY = {"ok": False, "skipped": "invalid_input", "error": "无效的通知跳转地址，仅支持 http:// 或 https://"}


@asynccontextmanager
async def configured(root, monkeypatch, handler, **overrides):
    host = await new_host(root)
    try:
        monkeypatch.setattr(delivery_gate, "local_now", lambda: NOW)
        storage.set_settings({
            "delivery_gate_enabled": "true",
            "delivery_dedup_hours": "24",
            "delivery_quiet_enabled": "false",
            "delivery_suppress_when_web_active": "true",
        })
        plugin = await enable(host, NOTIFY)
        public = {
            "open.feishu.cn", "oapi.dingtalk.com", "qyapi.weixin.qq.com",
            "sctapi.ftqq.com", "api2.pushdeer.com", "ntfy.sh",
        }
        mock_outbound(monkeypatch, plugin.ctx.http, handler, dns={h: ["1.1.1.1"] for h in public})
        await host.configure(
            NOTIFY,
            {
                "feishu_webhook_url": FEISHU,
                "dingtalk_webhook_url": DINGTALK,
                "enabled_channels": ["feishu", "dingtalk"],
                "quiet_hours_enabled": False,
                **overrides,
            },
            [],
        )
        yield host, plugin
    finally:
        await host.close()


async def publish(host, event, data):
    assert events.emit_domain_event(event, data)
    # emit_domain_event schedules the enqueue callback on the listener's loop.
    await asyncio.sleep(0)
    await asyncio.wait_for(host.get(NOTIFY).queue.join(), timeout=10)


def test_primary_form_matches_host_required_fields(root):
    async def scenario():
        host = await new_host(root)
        try:
            await enable(host, NOTIFY)
            package = host.get(NOTIFY)
            fields = package.schema["properties"]
            required = {
                "feishu": {"feishu_webhook_url"},
                "wecom": {"wecom_webhook_url"},
                "dingtalk": {"dingtalk_webhook_url"},
                "serverchan": {"serverchan_sendkey"},
                "pushdeer": {"pushdeer_key"},
                "ntfy": {"ntfy_topic"},
                "gotify": {"gotify_server_url", "gotify_token"},
                "webhook": {"generic_webhook_url"},
            }
            for name, expected in required.items():
                state = await host.configure(NOTIFY, {"primary_channel": name}, [])
                visible = {
                    key for key, field in fields.items()
                    if field.get("x-tier") != "advanced"
                    and matches_config(field.get("x-visible-when", {}), state["config"])
                }
                assert visible == expected | {"primary_channel"}
                assert set(state["missing"]) == expected
            assert package.manifest["docs"]["entry"] in package.files
        finally:
            await host.close()

    asyncio.run(scenario())


def test_fixed_services_reject_bad_credentials_before_http(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, NOTIFY)
            invalid = {
                "feishu_webhook_url": "https://evil.example/open-apis/bot/v2/hook/a",
                "wecom_webhook_url": "https://qyapi.weixin.qq.com.evil.example/hook",
                "dingtalk_webhook_url": "https://oapi.dingtalk.com@evil.example/hook",
                "serverchan_sendkey": "../bad/path?foo",
            }
            for key, value in (
                *invalid.items(),
                ("feishu_webhook_url", "https://open.feishu.cn/wrong"),
                ("wecom_webhook_url", "https://localhost/hook"),
                ("dingtalk_webhook_url", "http://127.0.0.1/hook"),
                ("serverchan_sendkey", "short"),
                ("serverchan_sendkey", "x" * 129),
            ):
                with pytest.raises(ValueError):
                    plugin.validate_config({key: value})
                with pytest.raises(PluginError):
                    await host.configure(NOTIFY, {key: value}, [])

            for key, value in (
                ("feishu_webhook_url", FEISHU + "\n"),
                ("wecom_webhook_url", WECOM + "\n"),
                ("dingtalk_webhook_url", DINGTALK + "\n"),
                ("serverchan_sendkey", "SCT_test-key\n"),
                ("wecom_webhook_url", WECOM + "@other"),
                ("dingtalk_webhook_url", DINGTALK + "@other"),
            ):
                with pytest.raises(PluginError, match="Schema"):
                    await host.configure(NOTIFY, {key: value}, [])

            # Validate again at dispatch, even if the vault supplies stale values.
            await host.configure(
                NOTIFY, {"enabled_channels": ["wecom", "dingtalk", "serverchan"]}, []
            )
            monkeypatch.setattr(plugin.ctx, "secrets", invalid)
            post = AsyncMock()
            monkeypatch.setattr(plugin.ctx.http, "post", post)
            result = await plugin.test_connection()
            assert not result.ok
            post.assert_not_called()
        finally:
            await host.close()

    asyncio.run(scenario())


def test_host_validates_generic_webhook_url_before_saving_secret(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, NOTIFY)
            for url in (
                "http://evil.example.com/hook", "http://localhost.example.com/hook",
                "https://user@hooks.example.com/hook", "https://hooks.example.com/a b",
                "https://hooks.example.com/a\\b", "https://hooks.example.com/hook#part",
                "https://hooks.example.com/hook\n", "https:///missing-host", "https://?key=missing-host",
            ):
                with pytest.raises(PluginError, match="Schema"):
                    await host.configure(NOTIFY, {"primary_channel": "webhook", "generic_webhook_url": url}, [])
            assert "generic_webhook_url" not in plugin.ctx.secrets

            for url in (
                "https://hooks.example.com/abc", "http://127.0.0.1:8080/hook",
                "http://localhost/hook", "http://[::1]:8080/hook",
            ):
                state = await host.configure(NOTIFY, {"primary_channel": "webhook", "generic_webhook_url": url}, [])
                assert not state["missing"] and plugin.ctx.secrets["generic_webhook_url"] == url
            state = await host.configure(NOTIFY, {"generic_webhook_url": ""}, ["generic_webhook_url"])
            assert state["missing"] == ["generic_webhook_url"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_host_network_tiers_for_all_destinations(root, monkeypatch):
    public = {
        "open.feishu.cn", "open.larksuite.com", "qyapi.weixin.qq.com", "oapi.dingtalk.com",
        "sctapi.ftqq.com", "api2.pushdeer.com", "ntfy.sh",
    }
    calls = []
    flags = {}

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(200, json={"code": 0, "errcode": 0})

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, NOTIFY)
            mock_outbound(
                monkeypatch, plugin.ctx.http, handler,
                dns={name: ["1.1.1.1"] for name in public} | {"gotify.example.com": [str(PRIVATE[0][1])]},
            )
            post = plugin.ctx.http.post

            async def record(url, **kwargs):
                flags[urlsplit(url).hostname] = (kwargs["allow_private"], kwargs["allow_loopback"])
                return await post(url, **kwargs)

            monkeypatch.setattr(plugin.ctx.http, "post", record)
            await host.configure(
                NOTIFY,
                {
                    "primary_channel": "gotify",
                    "gotify_server_url": "https://gotify.example.com",
                    "gotify_token": "gotify-test-token",
                },
                [],
            )
            assert not (await host.action(NOTIFY, "test_connection"))["ok"]
            assert not calls and flags["gotify.example.com"] == (False, False)

            await host.configure(
                NOTIFY,
                {
                    "enabled_channels": [
                        "feishu", "wecom", "dingtalk", "serverchan", "pushdeer", "ntfy", "webhook"
                    ],
                    "feishu_webhook_url": FEISHU.replace("open.feishu.cn", "open.larksuite.com"),
                    "wecom_webhook_url": WECOM,
                    "dingtalk_webhook_url": DINGTALK,
                    "serverchan_sendkey": "SCT_test-key",
                    "pushdeer_key": "pushdeer-test-key",
                    "ntfy_topic": "test-notify-topic",
                    "generic_webhook_url": "http://127.0.0.1:8080/hook",
                    "allow_private_endpoints": True,
                },
                [],
            )
            await publish(host, "approval.required", {"approval_id": "a1", "summary": "检查服务"})
            assert len(calls) == 8
            assert flags["gotify.example.com"] == (True, False)
            assert flags["127.0.0.1"] == (False, True)
            assert "generic_webhook_url" not in plugin.ctx.config
            assert plugin.ctx.secrets["generic_webhook_url"]
            calls.clear()
            (result,) = await host.notify_user(
                NotificationMessage(
                    "主机提醒", "检查服务", severity="urgent", bypass_quiet_hours=True,
                    dedup_key="host:all",
                )
            )
            assert result.ok and len(calls) == 8
            await host.configure(
                NOTIFY,
                {
                    "primary_channel": "webhook",
                    "enabled_channels": [],
                    "generic_webhook_url": "https://open.feishu.cn/hook",
                },
                [],
            )
            assert (await host.action(NOTIFY, "test_connection"))["ok"]
            assert all(flags[name] == (False, False) for name in public)
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("entry", ["send", "deliver_with_dedup", "notify_user"])
def test_channel_retry_only_resends_failed_destination(root, monkeypatch, entry):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "gotify.example.com" and calls.count(request.url.host) < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"code": 0})

    async def scenario():
        host = await new_host(root)
        storage.set_settings({
            "delivery_gate_enabled": "true",
            "delivery_dedup_hours": "24",
            "delivery_quiet_enabled": "false",
        })
        try:
            plugin = await enable(host, NOTIFY)
            mock_outbound(
                monkeypatch, plugin.ctx.http, handler,
                dns={"open.feishu.cn": ["1.1.1.1"], "gotify.example.com": ["1.1.1.1"]},
            )
            await host.configure(
                NOTIFY,
                {
                    "enabled_channels": ["gotify"],
                    "feishu_webhook_url": FEISHU,
                    "gotify_server_url": "https://gotify.example.com",
                    "gotify_token": "gotify-test-token",
                    "quiet_hours_enabled": False,
                },
                [],
            )
            channel = host.channel(plugin, "webhook_multi_notify")
            message = NotificationMessage(
                "主机提醒", "需要处理", dedup_key="" if entry == "send" else "host:42"
            )

            async def deliver():
                if entry == "send":
                    return await channel.send(message)
                if entry == "deliver_with_dedup":
                    return await plugin.ctx.deliver_with_dedup(channel, message)
                (result,) = await host.notify_user(message)
                return result

            async with asyncio.timeout(10):
                for attempt in (1, 2):
                    failure = await deliver()
                    assert not failure.ok and not failure.skipped_reason
                    assert "gotify" in failure.error
                    assert calls.count("open.feishu.cn") == 1
                    assert calls.count("gotify.example.com") == attempt
                success = await deliver()
                assert success.ok and not success.skipped_reason
                assert not plugin._partial_delivered
                assert calls.count("open.feishu.cn") == 1
                assert calls.count("gotify.example.com") == 3
                duplicate = await deliver()
                assert duplicate.ok
                if entry == "send":
                    assert not duplicate.skipped_reason
                    assert calls.count("open.feishu.cn") == 2
                    assert calls.count("gotify.example.com") == 4
                else:
                    assert duplicate.skipped_reason and len(calls) == 4
        finally:
            await host.close()

    asyncio.run(scenario())


def test_long_event_ids_are_distinct_without_bypassing_host_content_dedup(root, monkeypatch):
    received = []

    def handler(request):
        received.append(json.loads(request.content))
        return httpx.Response(200, json={})

    async def scenario():
        host = await new_host(root)
        storage.set_settings({
            "delivery_gate_enabled": "true",
            "delivery_dedup_hours": "24",
            "delivery_quiet_enabled": "false",
        })
        try:
            plugin = await enable(host, NOTIFY)
            mock_outbound(monkeypatch, plugin.ctx.http, handler, dns={"ntfy.sh": ["1.1.1.1"]})
            await host.configure(
                NOTIFY,
                {"primary_channel": "ntfy", "ntfy_topic": "notify-test", "quiet_hours_enabled": False},
                [],
            )
            events_to_send = []
            # The live hook gate checks that a host task_id still refers to an open todo.
            with storage.database() as db:
                for _ in range(2):
                    mid = db.execute(
                        "INSERT INTO messages(content,reply,created_at,archived) VALUES ('提醒','',?,0)",
                        (datetime.now().isoformat(),),
                    ).lastrowid
                    db.execute("INSERT INTO tasks(source_msg_id,status) VALUES (?,'todo')", (mid,))
                    events_to_send.append({"task_id": mid})
            prefix = "x" * 300
            for field in ("todo_id", "id", "dedup_key"):
                events_to_send.extend({field: f"{field}:{prefix}{suffix}"} for suffix in ("A", "B"))

            for count, identity in enumerate(events_to_send, start=1):
                payload = {"title": "待办", "content": f"领取快递 {count}", "day": "2026-12-18", **identity}
                await publish(host, "todo.due", payload)
                await publish(host, "todo.due", payload)
                assert len(received) == count
            assert all(
                item["title"] == "[Neko|Todo] 待办" and item["message"] == f"领取快递 {i}"
                for i, item in enumerate(received, 1)
            )
            # A different logical key must not defeat the host's separate content fingerprint.
            await publish(host, "todo.due", {"dedup_key": "new", "title": "待办", "content": "领取快递 1"})
            assert len(received) == len(events_to_send)
            with storage.database() as db:
                assert db.execute(
                    "SELECT reason FROM delivery_gate_log ORDER BY id DESC LIMIT 1"
                ).fetchone()[0] == "dedup_24h"
                keys = [
                    row["dedup_key"]
                    for row in db.execute(
                        "SELECT dedup_key FROM plugin_delivery_log WHERE plugin_id=? AND state='sent'",
                        (NOTIFY,),
                    )
                ]
            assert len(set(keys)) == len(events_to_send)
            assert all(re.fullmatch(r"wh:[a-f0-9]{40}", key) for key in keys)

            # The host admits approvals independently of content. Two keys sharing
            # more than 300 characters must still produce two distinct receipts.
            for suffix in ("A", "B"):
                data = {"tool_name": "审批", "summary": "确认操作", "dedup_key": f"approval:{prefix}{suffix}"}
                await publish(host, "approval.required", data)
                await publish(host, "approval.required", data)
            assert len(received) == len(events_to_send) + 2
            assert received[-1]["title"] == received[-2]["title"] == "[Neko|Approval] 审批"
        finally:
            await host.close()

    asyncio.run(scenario())


def test_online_web_user_gets_one_clean_feed_card_without_http(root, monkeypatch):
    async def scenario():
        async with configured(root, monkeypatch, AsyncMock()) as (host, plugin):
            monkeypatch.setattr(host, "web_online", lambda: True)
            post = AsyncMock()
            monkeypatch.setattr(plugin.ctx.http, "post", post)
            with storage.database() as db:
                db.execute(
                    "INSERT INTO messages(content,reply,created_at,archived) VALUES ('在吗','在',?,0)",
                    ((NOW - timedelta(seconds=10)).isoformat(),),
                )
            await publish(host, "decision.required", {"title": "选择方案", "summary": "请确认计划"})
            post.assert_not_called()
            with storage.database() as db:
                (row,) = db.execute(
                    "SELECT reply,delivery_event FROM messages WHERE delivery_event IS NOT NULL"
                ).fetchall()
                card = json.loads(row["delivery_event"])
                assert card["reason"] == "user_active_in_web"
                assert (card["title"], card["summary"]) == ("选择方案", "请确认计划")
                assert row["reply"] == "选择方案\n\n请确认计划"
                assert "【" not in row["reply"] and not re.search(r"[0-9a-f]{32}", row["reply"])
                (gate,) = db.execute("SELECT disposition,title FROM delivery_gate_log").fetchall()
                assert tuple(gate) == ("feed_silent", "选择方案")
                assert not db.execute("SELECT * FROM delivery_daily_quota").fetchall()

    asyncio.run(scenario())


@pytest.mark.parametrize("entry", ["event", "notify_user"])
def test_quiet_gate_queues_one_clean_morning_item_without_source_id(root, monkeypatch, entry):
    async def scenario():
        async with configured(root, monkeypatch, AsyncMock()) as (host, plugin):
            storage.set_settings({
                "delivery_quiet_enabled": "true",
                "delivery_quiet_start": "11:00",
                "delivery_quiet_end": "13:00",
            })
            post = AsyncMock()
            monkeypatch.setattr(plugin.ctx.http, "post", post)
            if entry == "event":
                await publish(host, "todo.due", {"title": "领取快递", "content": "到服务台领取"})
            else:
                (result,) = await host.notify_user(NotificationMessage("领取快递", "到服务台领取"))
                assert result.ok and result.skipped_reason == "gate:quiet_hours"
            post.assert_not_called()
            with storage.database() as db:
                (row,) = db.execute("SELECT * FROM delivery_deferred_items").fetchall()
                assert not row["source_id"] and row["occurrence_count"] == 1
                assert row["title"] == json.loads(row["meta_json"])["clean_title"] == "领取快递"
                assert row["summary"] == "到服务台领取"
                (gate,) = db.execute("SELECT disposition,title FROM delivery_gate_log").fetchall()
                assert tuple(gate) == ("defer_morning", "领取快递")
                assert not db.execute("SELECT * FROM delivery_daily_quota").fetchall()

    asyncio.run(scenario())


def test_event_and_notify_user_each_consume_one_quota_slot_for_three_channels(root, monkeypatch):
    calls = Counter()

    def handler(request):
        calls[request.url.host] += 1
        return httpx.Response(200, json={"code": 0, "errcode": 0})

    async def scenario():
        async with configured(
            root, monkeypatch, handler,
            enabled_channels=["feishu", "dingtalk", "ntfy"], ntfy_topic="quota-test",
        ) as (host, plugin):
            admit = AsyncMock(wraps=plugin.ctx.deliver_with_dedup)
            monkeypatch.setattr(plugin.ctx, "deliver_with_dedup", admit)
            await publish(host, "decision.required", {"title": "周计划", "summary": "请确认"})
            admit.assert_awaited_once()
            channel, message = admit.await_args.args
            assert channel is plugin
            assert (message.title, message.body) == ("周计划", "请确认")
            assert calls == {"open.feishu.cn": 1, "oapi.dingtalk.com": 1, "ntfy.sh": 1}
            with storage.database() as db:
                assert db.execute("SELECT used_normal FROM delivery_daily_quota").fetchone()[0] == 1
            (result,) = await host.notify_user(
                NotificationMessage("主机通知", "新消息", dedup_key="host:notification")
            )
            assert result.ok and not result.skipped_reason
            admit.assert_awaited_once()
            assert calls == {"open.feishu.cn": 2, "oapi.dingtalk.com": 2, "ntfy.sh": 2}
            with storage.database() as db:
                assert db.execute("SELECT used_normal FROM delivery_daily_quota").fetchone()[0] == 2
                assert [
                    tuple(row) for row in db.execute(
                        "SELECT title,delivery_state FROM delivery_gate_log ORDER BY id"
                    )
                ] == [("周计划", "sent"), ("主机通知", "sent")]
            assert not plugin._partial_delivered

    asyncio.run(scenario())


def test_partial_delivery_retries_only_failed_destinations_on_host_bus(root, monkeypatch):
    calls = Counter()

    def handler(request):
        name = request.url.host
        calls[name] += 1
        if name == "oapi.dingtalk.com" and calls[name] == 1:
            return httpx.Response(200, json={"errcode": 1, "errmsg": "rejected"})
        return httpx.Response(200, json={"code": 0, "errcode": 0})

    async def scenario():
        async with configured(
            root, monkeypatch, handler, subscribed_events=["dreaming.report_ready"],
        ) as (host, plugin):
            package = host.get(NOTIFY)
            receipts = []
            deliver = plugin.ctx.deliver_with_dedup

            async def record(channel, message):
                result = await deliver(channel, message)
                receipts.append(result)
                return result

            monkeypatch.setattr(plugin.ctx, "deliver_with_dedup", record)
            data = {"day": "2026-12-18", "summary": "本日报告"}
            await publish(host, "dreaming.report_ready", data)
            assert len(receipts) == 1 and not receipts[0].ok
            assert "钉钉" in receipts[0].error and "不会重复发送" in receipts[0].error
            assert calls == {"open.feishu.cn": 1, "oapi.dingtalk.com": 1}
            assert package.failures == 1
            panel = host.public(package)["status_panel"]
            assert [item["status"] for item in panel["checklist"]] == ["pass", "fail"]
            with storage.database() as db:
                assert db.execute("SELECT used_normal FROM delivery_daily_quota").fetchone()[0] == 0
                assert db.execute("SELECT state FROM plugin_delivery_log").fetchone()[0] == "failed"

            await publish(host, "dreaming.report_ready", data)
            assert receipts[1].ok and not receipts[1].skipped_reason
            assert calls == {"open.feishu.cn": 1, "oapi.dingtalk.com": 2}
            assert package.failures == 0 and not plugin._partial_delivered
            panel = host.public(package)["status_panel"]
            assert [item["status"] for item in panel["checklist"]] == ["pass", "pass"]
            await publish(host, "dreaming.report_ready", data)
            assert len(receipts) == 3 and receipts[2].skipped_reason == "deduplicated"
            assert calls == {"open.feishu.cn": 1, "oapi.dingtalk.com": 2}
            with storage.database() as db:
                (receipt,) = db.execute("SELECT channel_id,state FROM plugin_delivery_log").fetchall()
                assert tuple(receipt) == ("webhook_multi_notify", "sent")
                assert db.execute("SELECT used_normal FROM delivery_daily_quota").fetchone()[0] == 1

    asyncio.run(scenario())


def test_invalid_jump_urls_do_not_trip_host_circuit_breaker(root, monkeypatch):
    async def scenario():
        handler = AsyncMock()
        async with configured(root, monkeypatch, handler) as (host, _):
            tool = f"plugin__{NOTIFY}__send_notification"
            args = {"title": "Hi", "body": "Body", "url": "javascript:alert(1)"}
            for _ in range(6):
                result = await host.invoke(tool, args, host.binding(tool))
                assert result == INVALID_URL_REPLY
                assert host.get(NOTIFY).failures == 0
            assert host.public(host.get(NOTIFY))["status"] == "active"
            handler.assert_not_called()

    asyncio.run(scenario())


def test_repeated_partial_failures_count_towards_host_circuit_breaker(root, monkeypatch):
    calls = Counter()

    def handler(request):
        calls[request.url.host] += 1
        return httpx.Response(503 if request.url.host == "oapi.dingtalk.com" else 200, json={"code": 0})

    async def scenario():
        async with configured(root, monkeypatch, handler) as (host, _):
            for index in range(5):
                (result,) = await host.notify_user(NotificationMessage(f"通知 {index}", "待处理"))
                assert not result.ok and "部分通道发送失败" in result.error
            assert host.public(host.get(NOTIFY))["status"] == "degraded"
            assert await host.notify_user(NotificationMessage("后续通知", "待处理")) == []
            assert calls == {"open.feishu.cn": 5, "oapi.dingtalk.com": 5}

    asyncio.run(scenario())


def test_new_gate_ids_and_empty_keys_retry_by_content_and_sorted_ids(root, monkeypatch):
    calls = Counter()
    reject = True

    def handler(request):
        calls[request.url.host] += 1
        return httpx.Response(200, json={"code": 0, "errcode": int(reject)})

    async def scenario():
        nonlocal reject
        async with configured(root, monkeypatch, handler) as (host, plugin):
            message = NotificationMessage(
                "提醒", "新消息", group="工作", url="https://neko.example.org/",
                dedup_key="host-gate:1", metadata={"id": 4, "task_id": 9, "attempt": 1},
            )
            (first,) = await host.notify_user(message)
            assert not first.ok
            another_attempt = replace(
                message, dedup_key="host-gate:2", metadata={"task_id": 9, "id": 4, "attempt": 2}
            )
            (second,) = await host.notify_user(another_attempt)
            assert not second.ok
            assert calls == {"open.feishu.cn": 1, "oapi.dingtalk.com": 2}

            distinct = replace(message, dedup_key="", metadata={"id": 4, "task_id": 10})
            assert not (await plugin.send(distinct)).ok
            assert calls == {"open.feishu.cn": 2, "oapi.dingtalk.com": 3}
            reject = False
            (recovered,) = await host.notify_user(replace(message, dedup_key=""))
            assert recovered.ok and not recovered.skipped_reason
            assert (await plugin.send(distinct)).ok
            assert calls == {"open.feishu.cn": 2, "oapi.dingtalk.com": 5}
            assert not plugin._partial_delivered

    asyncio.run(scenario())


def test_manual_tool_and_connection_test_are_fresh_even_on_partial_failure(root, monkeypatch):
    calls = Counter()

    def handler(request):
        calls[request.url.host] += 1
        return httpx.Response(200, json={"code": 0, "errcode": 1})

    async def scenario():
        async with configured(root, monkeypatch, handler) as (_, plugin):
            message = NotificationMessage("测试", "内容", category="manual")
            assert not (await plugin.send(message)).ok
            assert len(plugin._partial_delivered) == 1
            for _ in range(2):
                result = await plugin.invoke_tool("send_notification", {"title": "测试", "body": "内容"})
                assert not result["ok"] and "钉钉" in result["error"]
                assert not (await plugin.test_connection()).ok
            assert calls == {"open.feishu.cn": 5, "oapi.dingtalk.com": 5}
            assert len(plugin._partial_delivered) == 1
            assert not (await plugin.send(message)).ok
            assert calls == {"open.feishu.cn": 5, "oapi.dingtalk.com": 6}
            with storage.database() as db:
                assert not db.execute("SELECT * FROM delivery_gate_log").fetchall()

    asyncio.run(scenario())


def test_partial_cache_evicts_oldest_expires_and_resets_with_configuration(root, monkeypatch):
    calls = Counter()

    def handler(request):
        calls[request.url.host] += 1
        return httpx.Response(200, json={"code": 0, "errcode": 1})

    async def scenario():
        async with configured(root, monkeypatch, handler) as (host, plugin):
            module = sys.modules[type(plugin).__module__]
            clock = 0.0
            monkeypatch.setattr(module, "monotonic", lambda: clock)
            monkeypatch.setattr(module, "_MAX_PARTIAL_ENTRIES", 2)

            async def attempt(key):
                result = await plugin.send(NotificationMessage("通知", "内容", dedup_key=key))
                assert not result.ok
                assert len(plugin._partial_delivered) <= 2

            for key in ("a", "b", "a", "c"):
                await attempt(key)
                clock += 1
            assert calls["open.feishu.cn"] == 3
            await attempt("b")  # Refreshing a made b the oldest entry.
            assert calls["open.feishu.cn"] == 4
            clock += 1800
            await attempt("b")
            assert calls["open.feishu.cn"] == 5 and len(plugin._partial_delivered) == 1
            await host.configure(NOTIFY, {
                "enabled_channels": ["dingtalk", "ntfy"], "ntfy_topic": "new-channel",
            }, [])
            assert not plugin._partial_delivered
            await attempt("b")
            assert calls["open.feishu.cn"] == 6 and calls["ntfy.sh"] == 1
        assert not plugin._partial_delivered and not plugin._in_flight

    asyncio.run(scenario())


def test_cancelling_retry_leader_preserves_shared_delivery_and_receipts(root, monkeypatch):
    async def scenario():
        calls = Counter()
        started, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            name = request.url.host
            calls[name] += 1
            if name == "oapi.dingtalk.com":
                if calls[name] == 1:
                    return httpx.Response(503)
                started.set()
                await release.wait()
            return httpx.Response(200, json={"code": 0, "errcode": 0})

        async with configured(root, monkeypatch, handler) as (_, plugin):
            message = NotificationMessage("提醒", "复查", dedup_key="retry")
            assert not (await plugin.send(message)).ok
            t1 = asyncio.create_task(plugin.send(message))
            t2 = asyncio.create_task(plugin.send(message))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                t1.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await t1
                assert not t2.done() and len(plugin._in_flight) == 1
            finally:
                release.set()
            assert (await asyncio.wait_for(t2, timeout=5)).ok
            assert calls == {"open.feishu.cn": 1, "oapi.dingtalk.com": 2}
            assert [item["status"] for item in plugin.get_status_panel()["checklist"]] == ["pass", "pass"]
            assert not plugin._partial_delivered and not plugin._in_flight and not plugin._active_tasks

    asyncio.run(scenario())


@pytest.mark.parametrize("retire", ["config", "unload"])
def test_concurrent_retries_share_fanout_and_retired_writes_do_not_survive(root, monkeypatch, retire):
    async def scenario():
        calls = Counter()
        started, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            calls[request.url.host] += 1
            if len(calls) == 2:
                started.set()
            await release.wait()
            return httpx.Response(200, json={"code": 0, "errcode": 1})

        async with configured(root, monkeypatch, handler) as (host, plugin):
            message = NotificationMessage("提醒", "复查", dedup_key="shared")
            sends = [asyncio.create_task(plugin.send(message)) for _ in range(2)]
            closing = None
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                if retire == "config":
                    await host.configure(NOTIFY, {"enabled_channels": []}, [])
                else:
                    closing = asyncio.create_task(plugin.on_unload())
                    await asyncio.sleep(0)
                    assert not closing.done()
            finally:
                release.set()
                results = await asyncio.gather(*sends)
                if closing:
                    await closing
            assert all(not result.ok for result in results)
            assert calls == {"open.feishu.cn": 1, "oapi.dingtalk.com": 1}
            assert not plugin._partial_delivered and not plugin._in_flight
            assert all(item["status"] == "pending" for item in plugin.get_status_panel()["checklist"])

    asyncio.run(scenario())


@pytest.mark.parametrize(("body", "detail"), [
    (b"<html>Bad Gateway</html>", "非 JSON 响应"),
    (b'["unexpected"]', "JSON 格式异常"),
])
def test_json_channels_report_friendly_errors_for_bad_http_200(root, monkeypatch, body, detail):
    def handler(request):
        return httpx.Response(200, content=body)

    async def scenario():
        async with configured(
            root, monkeypatch, handler,
            enabled_channels=["dingtalk", "wecom", "serverchan", "pushdeer"],
            wecom_webhook_url=WECOM, serverchan_sendkey="SCT_test-key", pushdeer_key="test-push-key",
        ) as (host, plugin):
            result = await plugin.send(NotificationMessage("测试", "内容"))
            assert not result.ok and not plugin._partial_delivered
            checks = host.public(host.get(NOTIFY))["status_panel"]["checklist"]
            assert {check["id"] for check in checks} == {
                "feishu", "wecom", "dingtalk", "serverchan", "pushdeer"
            }
            for check in checks:
                assert check["status"] == "fail" and detail in check["detail"]
                assert "请检查" in check["detail"]
            for text in ("Bad Gateway", "unexpected", "JSONDecodeError", "Expecting value"):
                assert text not in result.error and text not in str(checks)

    asyncio.run(scenario())


def test_jump_urls_reject_unsafe_tool_input_and_drop_invalid_channel_links(root, monkeypatch):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    async def scenario():
        async with configured(
            root, monkeypatch, handler, primary_channel="ntfy", enabled_channels=[], ntfy_topic="links",
        ) as (_, plugin):
            args = {"title": "提醒", "body": "内容"}
            assert await plugin.invoke_tool("unknown", args) == {
                "ok": False, "skipped": "invalid_tool", "error": "未知推送工具",
            }
            for url in (
                "javascript:alert(1)", "file:///etc/passwd", "data:text/plain,hello", "ftp://example.org",
                "https:///missing", "//example.org", " https://example.org", "https://example.org/a b",
                "https://example.org\\other", "https://exa\nmple.org", "https://example.org/\x00",
                "https://user@example.org", "https://user:example@example.org", "http://example.org:99999",
                "https://[::1", "https://bad..example.org",
            ):
                reply = await plugin.invoke_tool("send_notification", {**args, "url": url})
                assert reply == INVALID_URL_REPLY
            assert not sent
            for url in ("", " \t "):
                reply = await plugin.invoke_tool("send_notification", {**args, "url": url})
                assert reply["ok"] and "click" not in sent[-1]
            for url in ("https://neko.example.org/#todo", "http://neko.example.org:8080/notice"):
                reply = await plugin.invoke_tool("send_notification", {**args, "url": url})
                assert reply["ok"] and sent[-1]["click"] == url

            direct = await plugin.send(NotificationMessage("提醒", "内容", url="javascript:alert(1)"))
            assert direct.ok and "click" not in sent[-1]
            admit = AsyncMock(wraps=plugin.ctx.deliver_with_dedup)
            monkeypatch.setattr(plugin.ctx, "deliver_with_dedup", admit)
            event = await plugin.on_event("todo.due", {"title": "待办", "url": "file:///etc/passwd"})
            assert event.ok and "click" not in sent[-1]
            assert not admit.await_args.args[1].url
            assert len(sent) == 6

    asyncio.run(scenario())


def test_notify_feishu_ntfy_and_structured_tags(root, monkeypatch):
    captured: list[tuple[str, dict, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((str(request.url), dict(request.headers), request.content))
        return httpx.Response(200, json={"code": 0, "errcode": 0})

    async def scenario():
        host = await new_host(root)
        storage.set_settings({"delivery_quiet_enabled": "false"})
        try:
            plugin = await enable(host, NOTIFY, "local")
            mock_outbound(monkeypatch, plugin.ctx.http, handler, dns={
                "open.feishu.cn": ["1.1.1.1"],
                "ntfy.sh": ["1.1.1.1"],
            })
            await host.configure(
                NOTIFY,
                {
                    "primary_channel": "ntfy",
                    "enabled_channels": ["feishu"],
                    "feishu_webhook_url": FEISHU,
                    "feishu_sign_secret": "test-sign-secret-1234",
                    "ntfy_server_url": "https://ntfy.sh",
                    "ntfy_topic": "neko-private-topic-test",
                    "neko_web_base_url": "https://neko.example.com/",
                    "quiet_hours_enabled": False,
                    "min_subtask_duration_sec": 30,
                },
                [],
            )

            # Short subtask (<30s) is skipped
            skipped = await plugin.on_event(
                "subtask.completed",
                {"id": 1, "title": "Quick check", "duration_sec": 5, "summary": "ok"},
            )
            assert skipped is None
            assert len(captured) == 0

            # Eligible subtasks go to both Feishu (signed) and ntfy with a category tag.
            res = await plugin.on_event(
                "subtask.completed",
                {"id": 2, "title": "重构模块完成", "duration_sec": 45, "summary": "全部测试通过"},
            )
            assert res is not None and res.ok is True
            assert len(captured) == 2

            feishu_req = next(c for c in captured if "feishu" in c[0])
            feishu_body = json.loads(feishu_req[2].decode("utf-8"))
            assert feishu_body["sign"] and feishu_body["timestamp"]
            assert feishu_body["content"]["post"]["zh_cn"]["title"].startswith("[Neko|Subtask|Done]")

            ntfy_req = next(c for c in captured if "ntfy.sh" in c[0])
            ntfy_body = json.loads(ntfy_req[2].decode("utf-8"))
            assert ntfy_body["topic"] == "neko-private-topic-test"
            assert ntfy_body["click"] == "https://neko.example.com/"
            assert ntfy_body["title"].startswith("[Neko|Subtask|Done]")

            now = datetime.now().astimezone()
            await host.configure(
                NOTIFY,
                {
                    "quiet_hours_enabled": True,
                    "quiet_hours_start": (now - timedelta(hours=1)).strftime("%H:%M"),
                    "quiet_hours_end": (now + timedelta(hours=1)).strftime("%H:%M"),
                },
                [],
            )
            captured.clear()
            quiet = await plugin.send(NotificationMessage("普通通知", "请稍后查看"))
            assert quiet.skipped_reason == "quiet_hours" and not captured
            await publish(
                host,
                "approval.required",
                {"approval_id": "apr-1", "tool_name": "run_command", "summary": "请确认操作"},
            )
            assert len(captured) == 2
            ntfy_urgent = next(c for c in captured if "ntfy.sh" in c[0])
            ntfy_urgent_body = json.loads(ntfy_urgent[2].decode("utf-8"))
            assert ntfy_urgent_body["priority"] == 5
            assert ntfy_urgent_body["title"].startswith("[Neko|Approval]")
        finally:
            await host.close()

    asyncio.run(scenario())


def test_notify_feishu_errors_gotify_header_and_event_keys(root, monkeypatch):
    captured: list[tuple[str, dict, bytes]] = []
    feishu_response: dict = {"code": 19021, "msg": "sign match fail"}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((str(request.url), dict(request.headers), request.content))
        if "feishu" in str(request.url):
            return httpx.Response(200, json=feishu_response)
        return httpx.Response(200, json={"id": 1})

    async def scenario():
        nonlocal feishu_response
        host = await new_host(root)
        storage.set_settings({"delivery_quiet_enabled": "false"})
        try:
            plugin = await enable(host, NOTIFY, "local")
            mock_outbound(
                monkeypatch,
                plugin.ctx.http,
                handler,
                dns={
                    "open.feishu.cn": ["1.1.1.1"],
                    "gotify.example.com": ["1.1.1.1"],
                },
            )
            # Plaintext HTTP for non-loopback endpoints must be rejected
            with pytest.raises(ValueError, match="HTTPS"):
                plugin.validate_config(
                    {
                        "primary_channel": "gotify",
                        "gotify_server_url": "http://gotify.example.com",
                    }
                )
            for url in (
                "https://bad..example.com/hook", "https://.example.com/hook",
                "https://example.com./hook", "https://example.com:/hook",
            ):
                with pytest.raises(ValueError, match="无效的通知服务地址"):
                    plugin.validate_config({"gotify_server_url": url})
            # Loopback HTTP remains permitted
            plugin.validate_config(
                {
                    "primary_channel": "gotify",
                    "gotify_server_url": "http://127.0.0.1:8080",
                }
            )

            await host.configure(
                NOTIFY,
                {
                    "primary_channel": "gotify",
                    "enabled_channels": ["feishu"],
                    "feishu_webhook_url": FEISHU,
                    "gotify_server_url": "https://gotify.example.com",
                    "gotify_token": "gotify-secret-token-xyz",
                    "quiet_hours_enabled": False,
                },
                [],
            )

            # A provider rejection is still reported when another destination succeeds.
            res = await plugin.send(
                NotificationMessage(title="T1", body="B1", category="manual")
            )
            assert res.ok is False
            assert "部分通道发送失败" in res.error
            assert "feishu" in res.error

            # Gotify must pass token via X-Gotify-Key header, NEVER in URL query string
            gotify_req = next(c for c in captured if "gotify.example.com" in c[0])
            assert "token=" not in gotify_req[0]
            assert gotify_req[0].endswith("/message")
            hdrs = {k.lower(): v for k, v in gotify_req[1].items()}
            assert hdrs["x-gotify-key"] == "gotify-secret-token-xyz"

            # Feishu returning {"StatusCode": 19021} without code must also fail
            feishu_response = {"StatusCode": 19021, "StatusMessage": "bad sign"}
            res2 = await plugin.send(
                NotificationMessage(title="T2", body="B2", category="manual")
            )
            assert not res2.ok and "feishu" in res2.error

            # Missing event IDs must never produce literal "None" dedup_key
            seen_keys: list[str] = []
            orig_deliver = plugin.ctx.deliver_with_dedup

            async def spy_deliver(channel, msg):
                assert channel is plugin
                seen_keys.append(msg.dedup_key)
                return await orig_deliver(channel, msg)

            plugin.ctx.deliver_with_dedup = spy_deliver
            feishu_response = {"code": 0}
            await plugin.on_event("approval.required", {"tool_name": "run_command", "summary": "s1"})
            await plugin.on_event("approval.required", {"tool_name": "run_command", "summary": "s2"})
            assert len(seen_keys) == 2
            assert all("None" not in k for k in seen_keys)
            assert seen_keys[0] != seen_keys[1]

            # Bracketed title like "[build] Deploy" must still get structured [Neko|...] prefix;
            # short partial/needs_attention subtasks bypass duration cutoff; attempts & todo/echo IDs never collide
            captured.clear()
            seen_keys.clear()
            r_partial = await plugin.on_event(
                "subtask.completed",
                {
                    "subtask_id": 9,
                    "attempt": 1,
                    "title": "[build] 发布流水线",
                    "duration_sec": 2,
                    "closeout_status": "partial",
                    "summary": "待人工复核",
                },
            )
            assert r_partial is not None and r_partial.ok is True
            r_retry = await plugin.on_event(
                "subtask.completed",
                {
                    "subtask_id": 9,
                    "attempt": 2,
                    "title": "[build] 发布流水线",
                    "duration_sec": 45,
                    "summary": "重试完成",
                },
            )
            assert r_retry is not None and r_retry.ok is True
            assert seen_keys[0] != seen_keys[1]
            feishu_bodies = [json.loads(c[2].decode("utf-8")) for c in captured if "feishu" in c[0]]
            assert feishu_bodies[0]["content"]["post"]["zh_cn"]["title"].startswith("[Neko|Subtask|Done] [build]")

            captured.clear()
            seen_keys.clear()
            t1 = await plugin.on_event("todo.due", {"task_id": 1, "day": "2026-12-18", "content": "领取快递"})
            t2 = await plugin.on_event("todo.due", {"task_id": 2, "day": "2026-12-18", "content": "提交周报"})
            e1 = await plugin.on_event("echo.due", {"echo_id": 10, "due_date": "2026-12-18", "decision_quote": "回顾目标"})
            assert t1 is not None and t1.ok and t2 is not None and t2.ok and e1 is not None and e1.ok
            assert len(set(seen_keys)) == 3
            gotify_bodies = [json.loads(c[2].decode("utf-8")) for c in captured if "gotify.example.com" in c[0]]
            assert [b["message"] for b in gotify_bodies] == ["领取快递", "提交周报", "回顾目标"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_notify_redacts_secrets_before_truncation(root, monkeypatch):
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={})

    async def scenario():
        host = await new_host(root)
        storage.set_settings({"delivery_quiet_enabled": "false"})
        try:
            plugin = await enable(host, NOTIFY, "local")
            mock_outbound(monkeypatch, plugin.ctx.http, handler, dns={"ntfy.sh": ["1.1.1.1"]})
            await host.configure(
                NOTIFY,
                {
                    "primary_channel": "ntfy",
                    "ntfy_topic": "redact-test",
                    "ntfy_token": "ntfy-vault-secret-987654321",
                    "quiet_hours_enabled": False,
                },
                [],
            )
            # Secret spanning the 500-char on_event body cutoff must be redacted BEFORE truncation.
            api_key = "sk-proj-" + "Ab2c" * 8
            long_err = ("e" * 489) + " " + api_key + " tail"
            admit = AsyncMock(wraps=plugin.ctx.deliver_with_dedup)
            monkeypatch.setattr(plugin.ctx, "deliver_with_dedup", admit)
            res = await plugin.on_event(
                "subtask.failed",
                {
                    "subtask_id": "sub-redact-1",
                    "title": f"任务失败 token={api_key}",
                    "error": long_err,
                },
            )
            assert res is not None and res.ok
            assert len(captured) == 1
            sent = captured[0]
            admitted = admit.await_args.args[1]
            with storage.database() as db:
                gate = db.execute("SELECT title,summary FROM delivery_gate_log").fetchone()
            for text in (sent["message"], sent["title"], admitted.body, admitted.title, *gate):
                assert "sk-proj-" not in text and "[已脱敏]" in text

            # Vault secret spanning cutoff in direct channel send must also be redacted before truncation.
            captured.clear()
            vault_body = ("v" * 988) + " ntfy-vault-secret-987654321 end"
            res2 = await plugin.send(
                NotificationMessage(title="直发", body=vault_body, category="manual")
            )
            assert res2.ok and len(captured) == 1
            assert "ntfy-vault-secret" not in captured[0]["message"]
            assert "[已脱敏]" in captured[0]["message"]
        finally:
            await host.close()

    asyncio.run(scenario())
