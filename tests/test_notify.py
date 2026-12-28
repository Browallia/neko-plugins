"""Tests for neko-plugin-notify multi-channel Android push and HyperOS tag formatting."""

from __future__ import annotations

import asyncio
import json

import httpx
from conftest import enable, mock_outbound, new_host

from backend.core import storage

NOTIFY = "neko-plugin-notify"


def test_notify_feishu_ntfy_and_hyperos_tags(root, monkeypatch):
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
                    "enabled_channels": ["feishu", "ntfy"],
                    "feishu_webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook",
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

            # Long subtask (>=30s) delivers to both Feishu (signed) and ntfy with HyperOS tag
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

            # Urgent approval bypasses quiet hours
            await host.configure(
                NOTIFY,
                {"quiet_hours_enabled": True, "quiet_hours_start": "00:00", "quiet_hours_end": "23:59"},
                [],
            )
            captured.clear()
            app_res = await plugin.on_event(
                "approval.required",
                {"approval_id": "apr-1", "tool_name": "run_command", "summary": "rm -rf ./tmp"},
            )
            assert app_res is not None and app_res.ok is True
            assert len(captured) == 2
            ntfy_urgent = next(c for c in captured if "ntfy.sh" in c[0])
            ntfy_urgent_body = json.loads(ntfy_urgent[2].decode("utf-8"))
            assert ntfy_urgent_body["priority"] == 5
            assert ntfy_urgent_body["title"].startswith("[Neko|Approval]")

            # Ephemeral tunnel URL change pushes new HTTPS URL even during quiet hours
            captured.clear()
            tun_res = await plugin.on_event(
                "tunnel.online",
                {
                    "public_url": "https://reboot-demo.trycloudflare.com",
                    "mode": "cloudflare_quick",
                    "ephemeral": True,
                },
            )
            assert tun_res is not None and tun_res.ok is True
            assert len(captured) == 2
            ntfy_tun = next(c for c in captured if "ntfy.sh" in c[0])
            ntfy_tun_body = json.loads(ntfy_tun[2].decode("utf-8"))
            assert ntfy_tun_body["click"] == "https://reboot-demo.trycloudflare.com"
            assert ntfy_tun_body["title"].startswith("[Neko|Tunnel|Online]")
        finally:
            await host.close()

    asyncio.run(scenario())
