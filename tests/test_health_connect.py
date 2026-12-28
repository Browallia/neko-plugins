"""Integration tests for neko-plugin-health-connect (neko_simple_v1, Health Connect, Xiaomi CSV/ZIP, analytics, digest, views)."""

from __future__ import annotations

import asyncio
import json
import zipfile
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
from conftest import enable, mock_outbound, new_host

from neko_plugin_sdk import DigestRequest, ViewRenderContext

HEALTH = "neko-plugin-health-connect"


def test_health_connect_webhook_xiaomi_import_analytics_and_view(root, tmp_path):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, HEALTH, "local")
            today = date.today()
            # Seed 10 days of neko_simple_v1 via webhook so 30d Z-score baseline is active
            days_payload = []
            for i in range(10, 0, -1):
                d = (today - timedelta(days=i)).isoformat()
                days_payload.append(
                    {
                        "date": d,
                        "steps": 7500 + i * 200,
                        "active_energy_kcal": 420,
                        "resting_heart_rate": 58 + (i % 3),
                        "hrv_ms": 62 + (i % 5),
                        "spo2_pct": 98.0,
                        "sleep": {
                            "total_sleep_hours": 7.4,
                            "deep_hours": 1.6,
                            "light_hours": 4.1,
                            "rem_hours": 1.7,
                            "awake_hours": 0.3,
                        },
                        "workouts": [
                            {
                                "workout_type": "running",
                                "start_at": f"{d}T07:30:00+08:00",
                                "duration_min": 35,
                                "distance_km": 5.5,
                                "energy_kcal": 360,
                                "avg_hr": 148,
                            }
                        ]
                        if i % 2 == 0
                        else [],
                    }
                )
            req = SimpleNamespace(body=json.dumps({"days": days_payload}).encode("utf-8"))
            res = await plugin.handle_webhook(req)
            assert res["ok"] is True
            assert res["days"] == 10 and res["sleep"] == 10 and res["workouts"] == 5

            # Duplicate webhook is deduplicated
            dup = await plugin.handle_webhook(req)
            assert dup["duplicate"] == 1

            # Import Xiaomi Privacy Center ZIP (hlth_center_fitness_data.csv + hlth_center_sport_record.csv)
            tz = ZoneInfo("Asia/Shanghai")
            day_ts = int(datetime(today.year, today.month, today.day, 8, 0, tzinfo=tz).timestamp())
            bed_ts = int(datetime(today.year, today.month, today.day, 0, 15, tzinfo=tz).timestamp())
            wake_ts = int(datetime(today.year, today.month, today.day, 7, 45, tzinfo=tz).timestamp())
            fitness_csv = (
                "Uid,Sid,Key,Time,Value,UpdateTime\n"
                f'1001,watch6,day_steps,{day_ts},"{{""steps"": 11200, ""calories"": 510}}",{day_ts}\n'
                f'1001,watch6,resting_heart_rate,{day_ts},"{{""bpm"": 56}}",{day_ts}\n'
                f'1001,watch6,spo2,{day_ts},"{{""spo2"": 98}}",{day_ts}\n'
                f'1001,watch6,sleep,{wake_ts},"{{""sleep_deep_duration"": 110, ""sleep_light_duration"": 230, ""sleep_rem_duration"": 100, ""sleep_awake_duration"": 10, ""duration"": 440, ""bedtime"": {bed_ts}, ""wake_up_time"": {wake_ts}}}",{wake_ts}\n'
            )
            sport_csv = (
                "Uid,Sid,Key,Time,Value,UpdateTime\n"
                f'1001,watch6,outdoor_running,{day_ts},"{{""duration"": 2400, ""distance"": 6400, ""calories"": 420, ""avg_hrm"": 152}}",{day_ts}\n'
            )
            zip_path = tmp_path / "xiaomi-health-export.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("2026/hlth_center_fitness_data.csv", fitness_csv)
                zf.writestr("2026/hlth_center_sport_record.csv", sport_csv)

            await host.configure(HEALTH, {"xiaomi_import_path": str(zip_path)}, [])
            imp = await host.action(HEALTH, "import_xiaomi_archive")
            assert imp["ok"] is True, imp
            assert imp["data"]["days"] == 1 and imp["data"]["sleep"] == 1 and imp["data"]["workouts"] == 1

            # Verify recovery analytics, Z-scores, ACWR, and declarative stacked_bars view
            rec = await plugin.invoke_tool("hc_recovery_analysis", {"days": 7})
            assert rec["ok"] is True
            assert rec["recovery_score"] is not None and 0 <= rec["recovery_score"] <= 100
            assert rec["band"] in ("green", "yellow", "red")
            assert rec["acwr"]["acwr"] is not None

            view = await plugin.render_view("daily_dashboard", {"days": 7}, ViewRenderContext())
            assert view.status == "ok" and view.mode == "declarative"
            block_types = [b["type"] for b in view.spec["blocks"]]
            assert "kpi_grid" in block_types
            assert "stacked_bars" in block_types

            # Read-only digest works cleanly
            digest = await plugin.collect_digest(
                DigestRequest(scope="daily", period_key=today.isoformat(), start_date=today.isoformat(), end_date=today.isoformat())
            )
            assert digest.status == "ok" and digest.metrics
        finally:
            await host.close()

    asyncio.run(scenario())


def test_health_connect_webdav_pull_with_health_connect_json(root, monkeypatch):
    today = date.today().isoformat()
    hc_payload = {
        "records": [
            {"recordType": "StepsRecord", "endTime": f"{today}T12:00:00+08:00", "count": 9300},
            {"recordType": "RestingHeartRateRecord", "time": f"{today}T08:00:00+08:00", "beatsPerMinute": 57},
            {"recordType": "OxygenSaturationRecord", "time": f"{today}T08:00:00+08:00", "percentage": 98.5},
        ]
    }
    propfind_xml = f"""<?xml version="1.0" encoding="utf-8"?>
    <D:multistatus xmlns:D="DAV:">
      <D:response><D:href>/dav/NekoHealth/</D:href></D:response>
      <D:response><D:href>/dav/NekoHealth/{today}.json</D:href></D:response>
    </D:multistatus>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PROPFIND":
            return httpx.Response(207, text=propfind_xml)
        if request.method == "GET" and request.url.path.endswith(f"{today}.json"):
            return httpx.Response(200, json=hc_payload)
        return httpx.Response(404)

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, HEALTH, "local")
            mock_outbound(monkeypatch, plugin.ctx.http, handler, dns={"dav.jianguoyun.com": ["1.1.1.1"]})
            await host.configure(
                HEALTH,
                {
                    "sync_mode": "webdav",
                    "webdav_url": "https://dav.jianguoyun.com/dav/NekoHealth/",
                    "webdav_username": "user@example.com",
                    "webdav_password": "app-password-1234",
                },
                [],
            )
            res = await host.action(HEALTH, "sync_now")
            assert res["ok"] is True, res
            assert res["data"]["imported_files"] == 1
            summ = await plugin.invoke_tool("hc_get_summary", {"days": 3})
            assert summ["averages"]["steps"] == 9300
        finally:
            await host.close()

    asyncio.run(scenario())
