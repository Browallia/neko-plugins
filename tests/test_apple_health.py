import asyncio
import hashlib
import importlib
import io
import json
import re
import socket
import sqlite3
import stat
import zipfile
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from threading import Event, get_ident
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
import uvicorn
from conftest import APPLE, REPO, STRONG, enable, new_host

import neko_plugin_sdk
from backend import app as web
from backend.api.plugins import INTERNAL_PLUGIN_PATH
from backend.core import events
from backend.knowledge import dreaming
from backend.plugins import manager
from backend.plugins.manifest import HOST_VERSION, version_key
from backend.plugins.sdk import WebhookRequest
from backend.safety.broker import get_approval_broker
from neko_plugin_sdk import DigestFact, DigestItem, DigestRequest, ViewRenderContext

API = f"/api/plugins/{APPLE}"
INGEST = f"{API}/webhooks/ingest"
PREFIX = f"plugin__{APPLE}__"
TOKEN = "meQWd6_Health_Example_1RH-ypnXEgf8DfKW"
ZONE = ZoneInfo("Asia/Shanghai")
HOST_AUTH = {"Authorization": f"Bearer {STRONG}"}
INGEST_AUTH = {"Authorization": f"Bearer {TOKEN}"}
TOOLS = {
    "health_get_summary",
    "health_list_workouts",
    "health_training_trends",
    "health_recovery_analysis",
    "health_manage_goals",
    "health_sync_status",
}


def shortcut(day="2026-12-18", steps="8420"):
    return {
        "schema": "neko_simple_v1",
        "date": day,
        "timezone": "Asia/Shanghai",
        "metrics": {
            "steps": steps,
            "active_energy_kcal": 465.2,
            "resting_heart_rate": 56,
        },
        "sleep": {
            "start_at": "2026-12-17T23:35:00+08:00",
            "end_at": "2026-12-18T07:10:00+08:00",
            "total_hours": 7.25,
            "deep_hours": 1.4,
            "core_hours": 4.1,
            "rem_hours": 1.75,
        },
        "workouts": [
            {
                "workout_type": "running",
                "start_at": "2026-12-18T07:40:00+08:00",
                "end_at": "2026-12-18T08:15:00+08:00",
                "duration_sec": 2100,
                "distance_km": 6.2,
                "active_energy_kcal": 410,
                "avg_heart_rate": 152,
                "max_heart_rate": 168,
            }
        ],
    }


def hae():
    return {
        "data": {
            "metrics": [
                {
                    "name": "step_count",
                    "units": "count",
                    "data": [
                        {"date": "2026-12-18 06:00:00 +0800", "qty": 4000},
                        {"date": "2026-12-18 22:00:00 +0800", "qty": 5000},
                    ],
                },
                {
                    "name": "weight_body_mass",
                    "units": "lb",
                    "data": [
                        {"date": "2026-12-18 06:00:00 +0800", "qty": 150},
                    ],
                },
                {
                    "name": "active_energy",
                    "units": "kJ",
                    "data": [
                        {"date": "2026-12-18 06:00:00 +0800", "qty": 1840.96},
                    ],
                },
                {
                    "name": "sleep_analysis",
                    "data": [
                        {
                            "sleepStart": "2026-12-17 22:50:00 +0800",
                            "sleepEnd": "2026-12-18 06:30:00 +0800",
                            "totalSleep": 7.5,
                            "deep": 1.5,
                            "core": 4,
                            "rem": 2,
                            "awake": 0.1,
                            "inBed": 7.6,
                        }
                    ],
                },
            ],
            "workouts": [
                {
                    "id": "workout-uuid-1",
                    "name": "Running",
                    "start": "2026-12-17T23:40:12Z",
                    "end": "2026-12-18T00:15:00Z",
                    "duration": 2090,
                    "distance": {"qty": 4, "units": "mi"},
                    "activeEnergyBurned": {"qty": 1673.6, "units": "kJ"},
                    "heartRate": {"avg": 151, "max": 169},
                }
            ],
        }
    }


@pytest.mark.parametrize(
    ("label", "kind"),
    [
        ("跑步", "running"),
        ("步行", "walking"),
        ("骑行", "cycling"),
        ("游泳", "swimming"),
        ("传统力量训练", "strength"),
        ("功能性力量训练", "strength"),
        ("徒步", "hiking"),
        ("瑜伽", "yoga"),
        ("高强度间歇训练", "hiit"),
    ],
)
def test_health_auto_export_localized_workout_types(root, label, kind):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            payload = hae()
            payload["data"]["workouts"][0]["name"] = label
            assert (await plugin.handle_webhook(req(payload, "hae")))["ok"]
            result = await plugin.invoke_tool(
                "health_list_workouts", {"end_date": "2026-12-18", "workout_type": kind}
            )
            assert [row["workout_type"] for row in result["workouts"]] == [kind]
        finally:
            await host.close()

    asyncio.run(scenario())


def req(payload, format_name="auto", *, raw=False):
    return WebhookRequest(
        "ingest",
        "POST",
        {"format": format_name},
        {},
        payload if raw else json.dumps(payload).encode(),
        None,
    )


@pytest.mark.parametrize("supports_invalidation", [True, False])
def test_webhook_invalidates_digest_only_after_a_health_write(
    root, monkeypatch, supports_invalidation
):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            ctx = SimpleNamespace(
                config=plugin.ctx.config, notify_state_changed=lambda: None
            )
            invalidations = []

            def invalidate():
                with plugin.store.connect() as db:
                    invalidations.append(
                        db.execute("SELECT steps FROM daily_metrics").fetchone()[0]
                    )

            if supports_invalidation:
                ctx.invalidate_digest_cache = invalidate
            payload = shortcut()
            sleep_only = {
                "schema": payload["schema"],
                "date": payload["date"],
                "sleep": {**payload["sleep"], "total_hours": 5},
            }
            with monkeypatch.context() as patch:
                patch.setattr(plugin, "ctx", ctx)
                assert not (await plugin.handle_webhook(req({"date": "invalid"})))["ok"]
                first = await plugin.handle_webhook(req(payload))
                assert first["ok"] and not first["duplicate"]
                repeat = await plugin.handle_webhook(req(payload))
                assert repeat["ok"] and repeat["duplicate"]
                skipped = await plugin.handle_webhook(req(sleep_only))
                assert skipped["ok"] and not skipped["duplicate"]
                assert skipped["sleep_upserted"] == 0
            assert invalidations == ([8420] if supports_invalidation else [])
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("supports_stacked_bars", [True, False], ids=["stacked", "legacy"])
def test_sleep_trend_digest_and_dashboard(root, monkeypatch, supports_stacked_bars):
    if supports_stacked_bars:
        sanitizer = pytest.importorskip("backend.plugins.stacked_bars").sanitize_stacked_bars
    else:
        monkeypatch.delattr(neko_plugin_sdk, "VIEW_DECLARATIVE_BLOCKS", raising=False)

    def assert_no_null(value):
        assert value is not None
        if isinstance(value, dict):
            for child in value.values():
                assert_no_null(child)
        elif isinstance(value, list):
            for child in value:
                assert_no_null(child)

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            await host.configure(
                APPLE,
                {"sync_mode": "webhook", "public_base_url": "https://health.example.test", "ingest_token": TOKEN},
                [],
            )
            full_stages = {"deep_hours": 1.5, "core_hours": 4.5, "rem_hours": 2.0, "awake_hours": 0.5}
            for day, sleep in (
                ("2026-12-13", {"total_hours": 6, **full_stages}),  # Outside the 7-day window
                ("2026-12-15", {"total_hours": 7}),  # No stages, times, or efficiency
                ("2026-12-17", {"total_hours": 6.5, "core_hours": 4.5, "awake_hours": 0}),
                ("2026-12-20", {
                    "start_at": "2026-12-19T22:45:00+08:00",
                    "end_at": "2026-12-20T07:15:00+08:00",
                    "total_hours": 8,
                    **full_stages,
                }),
            ):
                payload = {"schema": "neko_simple_v1", "date": day, "sleep": sleep}
                assert (await plugin.handle_webhook(req(payload)))["ok"]

            request = DigestRequest("daily", "2026-12-20", "2026-12-19", "2026-12-19", ZONE.key)
            raw_digest = (await plugin.collect_digest(request)).sparkline
            params = {"date": "2026-12-20", "days": 14}
            projected_dashboard = await host.render_view(APPLE, "daily_dashboard", params)
            [section] = await host.collect_briefing_sections(
                period_type="daily", period_key=request.period_key,
                start_date=request.start_date, end_date=request.end_date,
                timezone_name=ZONE.key, plugin_id=APPLE, base_date=request.period_key,
            )
            dates = ["2026-12-15", "2026-12-17", "2026-12-20"]
            totals = [7, 6.5, 8]
            assert raw_digest["values"] == totals and raw_digest["dates"] == dates
            assert "bar_line_chart" in {b["type"] for b in projected_dashboard["spec"]["blocks"]}
            if not supports_stacked_bars:
                assert "kind" not in raw_digest
                assert section["sparkline"]["dates"] == dates
                assert [b["type"] for b in projected_dashboard["spec"]["blocks"]].count("stacked_bar") == 1
                assert not any(b["type"] == "stacked_bars" for b in projected_dashboard["spec"]["blocks"])
                return

            raw_view = await plugin.render_view("daily_dashboard", params, ViewRenderContext())
            [raw_block] = [b for b in raw_view.spec["blocks"] if b["type"] == "stacked_bars"]
            [projected_block] = [b for b in projected_dashboard["spec"]["blocks"] if b["type"] == "stacked_bars"]
            for raw, projected, discriminator in (
                (raw_digest, section["sparkline"], "kind"),
                (raw_block, projected_block, "type"),
            ):
                assert raw[discriminator] == "stacked_bars"
                assert_no_null(raw)
                sanitized = sanitizer(raw, redact=lambda text: text)
                assert sanitized is not None
                assert projected == {discriminator: "stacked_bars", **sanitized}
                assert [series["key"] for series in projected["series"]] == list(full_stages)
                assert projected["target"]["value"] == 7.5
                assert [item["date"] for item in projected["items"]] == dates
                assert [item["total"] for item in projected["items"]] == totals
                totals_only, partial, full = projected["items"]
                assert not any(totals_only["segments"].values())
                assert "未记录睡眠分期" in totals_only["detail"]["summary"]
                assert "meta" not in totals_only["detail"]
                assert partial["segments"] == dict.fromkeys(full_stages, 0) | {"core_hours": 4.5}
                assert {row["key"] for row in partial["detail"]["breakdown"]} == {"deep_hours", "rem_hours"}
                assert all(row["share_display"] == "—" for row in partial["detail"]["breakdown"])
                assert full["segments"] == full_stages
                assert full["detail"] == {"meta": [
                    {"label": "入睡", "value": "22:45"},
                    {"label": "醒来", "value": "07:15"},
                    {"label": "睡眠效率", "value": "94.1%"},
                ]}

            totals_only_dashboard = await host.render_view(
                APPLE, "daily_dashboard", {"date": "2026-12-15", "days": 2}
            )
            assert "bar_line_chart" in [b["type"] for b in totals_only_dashboard["spec"]["blocks"]]
            assert not any(b["type"] == "stacked_bars" for b in totals_only_dashboard["spec"]["blocks"])
        finally:
            await host.close()

    asyncio.run(scenario())


def test_morning_upload_refreshes_cached_fallback_card(root, monkeypatch):
    now = datetime(2026, 12, 24, 8, tzinfo=ZONE)

    class BriefingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(manager.digest_bus, "datetime", BriefingClock)

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE, kind="registry")
            if not callable(getattr(plugin.ctx, "invalidate_digest_cache", None)):
                pytest.skip("需要支持早报缓存失效的宿主")
            await host.configure(
                APPLE,
                {
                    "sync_mode": "webhook",
                    "public_base_url": "https://health.example.test",
                    "ingest_token": TOKEN,
                },
                [],
            )
            today = now.date()
            yesterday = today - timedelta(days=1)
            earlier = today - timedelta(days=3)
            request = DigestRequest(
                "daily",
                today.isoformat(),
                yesterday.isoformat(),
                yesterday.isoformat(),
                ZONE.key,
            )

            async def upload(day, hours):
                payload = {
                    "schema": "neko_simple_v1",
                    "date": day.isoformat(),
                    "sleep": {
                        "start_at": f"{day}T00:00:00+08:00",
                        "end_at": f"{day}T06:00:00+08:00",
                        "total_hours": hours,
                    },
                }
                assert (await plugin.handle_webhook(req(payload)))["ok"]

            await upload(earlier, 6.0)
            await upload(yesterday, 5.2)
            [fallback] = await host.digest_bus.briefing_sections(request, now=now)
            assert "昨晚睡眠待同步" in fallback["subtitle"]
            [cached] = host.digest_bus.cached("daily", today.isoformat(), current=True)
            assert cached["sparkline"]["dates"] == [
                earlier.isoformat(),
                yesterday.isoformat(),
            ]
            assert cached["sparkline"]["values"] == [6.0, 5.2]

            await upload(today, 7.5)
            assert not host.digest_bus.cached("daily", today.isoformat(), current=True)
            [updated] = await host.digest_bus.briefing_sections(request, now=now)
            assert f"昨晚睡眠（{today:%m-%d} 醒来）" in updated["subtitle"]
            assert updated["sparkline"]["dates"] == [
                earlier.isoformat(),
                yesterday.isoformat(),
                today.isoformat(),
            ]
            assert updated["sparkline"]["values"] == [6.0, 5.2, 7.5]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_adapters_merge_units_priority_concurrency_and_schema(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            first = req(shortcut())
            results = await asyncio.gather(
                *(plugin.handle_webhook(first) for _ in range(10))
            )
            assert sum(not r["duplicate"] for r in results) == 1
            lower = await plugin.handle_webhook(req(shortcut(steps=3000), "simple"))
            assert lower["ok"]
            assert (await plugin.handle_webhook(req(hae(), "hae")))["ok"]
            lower = shortcut(steps=22222)
            lower["metrics"]["hrv_ms"] = 49
            assert (await plugin.handle_webhook(req(lower)))["ok"]
            summary = await plugin.invoke_tool(
                "health_get_summary", {"end_date": "2026-12-18", "days": 1}
            )
            day = summary["daily"][0]
            assert day["steps"] == 9000
            assert day["weight_kg"] == pytest.approx(68.03886)
            assert day["active_energy_kcal"] == 440
            assert day["resting_heart_rate"] == 56 and day["hrv_ms"] == 49
            assert day["total_sleep_hours"] == 7.5 and day["rem_hours"] == 2
            workouts = (await plugin.invoke_tool("health_list_workouts", {}))[
                "workouts"
            ]
            assert len(workouts) == 1
            assert workouts[0]["distance_km"] == pytest.approx(6.43738)
            assert workouts[0]["active_energy_kcal"] == 400
            assert workouts[0]["avg_pace_sec_per_km"] == 324.7
            assert workouts[0]["max_heart_rate"] == 169
            assert workouts[0]["workout_day"] == "2026-12-18"
            with plugin.store.connect() as db:
                assert {
                    r[0]
                    for r in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    )
                } == {
                    "daily_metrics",
                    "workouts",
                    "sleep_sessions",
                    "fitness_goals",
                    "ingest_batches",
                    "remote_cursors",
                }
                assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert stat.S_IMODE(plugin.store.path.stat().st_mode) == 0o600
            assert stat.S_IMODE(plugin.store.directory.stat().st_mode) == 0o700
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("payload", "format_name", "raw"),
    [
        (b"{broken", "auto", True),
        (b"\xff", "auto", True),
        (None, "auto", False),
        ({"schema": []}, "auto", False),
        ({"schema": "neko_simple_v1"}, "hae", False),
        ({"date": "20261218"}, "simple", False),
        ({"date": "2026-12-18"}, "xml", False),
        ({"data": {"metrics": {}}}, "auto", False),
        (
            {"date": "2026-12-18", "metrics": {"steps": "NaN", "weight_kg": -50}},
            "simple",
            False,
        ),
    ],
)
def test_invalid_payload_is_structured(root, payload, format_name, raw):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            result = await plugin.handle_webhook(req(payload, format_name, raw=raw))
            assert not result["ok"] and result["error"]
        finally:
            await host.close()

    asyncio.run(scenario())


XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE HealthData [
<!ELEMENT HealthData (Record|Workout)*>
<!ELEMENT Record EMPTY>
]>
<HealthData>
<Record type="HKQuantityTypeIdentifierStepCount" unit="count" value="400" startDate="2026-12-18 00:07:00 +0800"/>
<Record type="HKQuantityTypeIdentifierStepCount" unit="count" value="400" startDate="2026-12-18 00:07:00 +0800"/>
<Record type="HKQuantityTypeIdentifierStepCount" unit="count" value="350" startDate="2026-12-18 03:00:00 +0800"/>
<Record type="HKQuantityTypeIdentifierOxygenSaturation" unit="%" value="0.97" startDate="2026-12-18 03:00:00 +0800"/>
<Record type="HKCategoryTypeIdentifierSleepAnalysis" value="HKCategoryValueSleepAnalysisAsleepDeep" startDate="2026-12-17 23:00:00 +0800" endDate="2026-12-17 23:30:00 +0800"/>
<Record type="HKCategoryTypeIdentifierSleepAnalysis" value="HKCategoryValueSleepAnalysisAsleepCore" startDate="2026-12-17 23:30:00 +0800" endDate="2026-12-18 05:00:00 +0800"/>
<Record type="HKCategoryTypeIdentifierSleepAnalysis" value="HKCategoryValueSleepAnalysisAsleepREM" startDate="2026-12-18 05:00:00 +0800" endDate="2026-12-18 06:30:00 +0800"/>
<Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="35" durationUnit="min"
 startDate="2026-12-18 07:40:00 +0800" endDate="2026-12-18 08:15:00 +0800">
 <WorkoutStatistics type="HKQuantityTypeIdentifierDistanceWalkingRunning" sum="4" unit="mi"/>
 <WorkoutStatistics type="HKQuantityTypeIdentifierActiveEnergyBurned" sum="1673.6" unit="kJ"/>
 <WorkoutStatistics type="HKQuantityTypeIdentifierHeartRate" average="152" maximum="169" unit="count/min"/>
</Workout>
</HealthData>
"""


def zip_data(*members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members:
            archive.writestr(name, data)
    return buffer.getvalue()


def test_local_history_action_xml_zip_and_dedup(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            await plugin.handle_webhook(req(shortcut()))
            invalidations = []

            def invalidate():
                with plugin.store.connect() as db:
                    invalidations.append(
                        db.execute("SELECT steps FROM daily_metrics").fetchone()[0]
                    )

            monkeypatch.setattr(
                plugin.ctx, "invalidate_digest_cache", invalidate, raising=False
            )
            xml = root / "export.xml"
            xml.write_bytes(XML)
            zipped = root / "export.zip"
            zipped.write_bytes(zip_data(("apple_health_export/export.xml", XML)))
            for path, expected in ((xml, "ok"), (zipped, "duplicate")):
                await host.configure(APPLE, {"import_path": str(path)}, [])
                result = await host.action(APPLE, "import_local_export")
                assert result["ok"]
                await plugin.import_task
                assert plugin.import_state["status"] == expected, plugin.import_state
                assert plugin.import_state["records_processed"] == 8
            assert invalidations == [750]
            summary = await plugin.invoke_tool(
                "health_get_summary", {"end_date": "2026-12-18", "days": 1}
            )
            assert summary["daily"][0]["steps"] == 750
            assert summary["daily"][0]["spo2_pct"] == 97
            assert summary["daily"][0]["deep_hours"] == 0.5
            assert summary["daily"][0]["total_sleep_hours"] == 7.5
            workouts = (await plugin.invoke_tool("health_list_workouts", {}))[
                "workouts"
            ]
            assert len(workouts) == 1 and workouts[0]["duration_sec"] == 2100
            assert workouts[0]["max_heart_rate"] == 169
            assert workouts[0]["active_energy_kcal"] == 400
            assert (await host.action(APPLE, "verify_storage"))["ok"]
            assert "文件已导入过，已跳过" in plugin.get_status_panel()["alerts"][0]["text"]
            assert not list(plugin.store.directory.glob("apple-health-*"))
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("name", "raw", "error"),
    [
        (
            "export.xml",
            b'<!DOCTYPE HealthData SYSTEM "file:///etc/passwd"><HealthData/>',
            "外部 XML DTD",
        ),
        (
            "export.xml",
            b'<!DOCTYPE HealthData [<!ENTITY x SYSTEM "file:///etc/passwd">]><HealthData>&x;</HealthData>',
            "XML 实体",
        ),
        ("export.xml", "<HealthData/>".encode("utf-16"), "UTF-8"),
        ("export.zip", zip_data(("../bad", b"x"), ("export.xml", XML)), "不安全路径"),
        (
            "export.zip",
            zip_data(("export.xml", XML), ("other/export.xml", XML)),
            "恰好",
        ),
    ],
)
def test_history_rejects_unsafe_inputs(root, name, raw, error):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            path = root / name
            path.write_bytes(raw)
            await host.configure(APPLE, {"import_path": str(path)}, [])
            await host.action(APPLE, "import_local_export")
            await plugin.import_task
            assert plugin.import_state["status"] == "error"
            assert error in plugin.import_state["error"]
            assert plugin.store.status()["last_success"] is None
        finally:
            await host.close()

    asyncio.run(scenario())


def test_sleep_episodes_group_cross_midnight_and_evening_nap(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            spans = [
                ("deep", "2026-12-17T23:00:00", "2026-12-17T23:30:00"),
                ("core", "2026-12-18T00:10:00", "2026-12-18T06:00:00"),
                ("asleep", "2026-12-18T00:15:00", "2026-12-18T06:00:00"),
                ("core", "2026-12-18T19:10:00", "2026-12-18T20:10:00"),
            ]
            payload = {
                "data": {
                    "metrics": [
                        {
                            "name": "sleep_analysis",
                            "data": [
                                {"stage": stage, "start": start, "end": end}
                                for stage, start, end in spans
                            ],
                        }
                    ]
                }
            }
            assert (await plugin.handle_webhook(req(payload)))["sleep_upserted"] == 1
            summary = await plugin.invoke_tool(
                "health_get_summary", {"end_date": "2026-12-19", "days": 3}
            )
            assert len(summary["daily"]) == 1
            assert summary["daily"][0]["day"] == "2026-12-18"
            assert summary["daily"][0]["total_sleep_hours"] == pytest.approx(7.33333)
        finally:
            await host.close()

    asyncio.run(scenario())


def test_history_expansion_limit_and_transaction_rollback(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            module = __import__(
                plugin.__module__.rpartition(".")[0] + ".apple_export", fromlist=[""]
            )
            monkeypatch.setattr(module, "MAX_EXPANDED", len(XML) + 100)
            path = root / "export.zip"
            path.write_bytes(zip_data(("export.xml", XML + b" " * 1000)))
            await host.configure(APPLE, {"import_path": str(path)}, [])
            await host.action(APPLE, "import_local_export")
            await plugin.import_task
            assert "体积" in plugin.import_state["error"]
            path = root / "broken.xml"
            path.write_bytes(XML.replace(b"</HealthData>", b"</Broken>"))
            await host.configure(APPLE, {"import_path": str(path)}, [])
            await host.action(APPLE, "import_local_export")
            await plugin.import_task
            assert plugin.import_state["status"] == "error"
            with sqlite3.connect(plugin.store.path) as db:
                assert (
                    db.execute("SELECT COUNT(*) FROM daily_metrics").fetchone()[0] == 0
                )
            cancelled = Event()
            cancelled.set()
            with pytest.raises(ValueError, match="取消"):
                module.import_history(
                    plugin.store, path, ZONE, cancelled, lambda _: None
                )
        finally:
            await host.close()

    asyncio.run(scenario())


@asynccontextmanager
async def host_client(kind):
    if kind == "local":
        transport = httpx.ASGITransport(app=web.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            yield client
        return
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(web.app, lifespan="off", log_level="warning")
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("隔离 Uvicorn 未能启动")
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(base_url=base_url, trust_env=False) as client:
                yield client
        finally:
            server.should_exit = True
            await task


@pytest.mark.parametrize("kind", ["registry", "local"])
def test_host_080_install_ingest_and_agent_bridge(root, monkeypatch, kind, source_registry):
    assert version_key(HOST_VERSION) >= version_key("0.8.0")
    monkeypatch.setattr(web, "TOKEN", STRONG)

    broker = get_approval_broker()
    publish = events.publish
    approved = []

    def approve_health_tools(event_type, key=None, data=None):
        publish(event_type, key, data)
        if event_type == "approval_required":
            name = data["approval"]["tool_name"]
            assert name.startswith(PREFIX) and name.removeprefix(PREFIX) in TOOLS
            approved.append(name)
            broker.resolve(key, "once")

    # A local plugin with outbound permission is escalated by the host.
    monkeypatch.setattr(events, "publish", approve_health_tools)

    async def scenario():
        host = await new_host(root)
        previous = manager.host()
        manager.set_host(host)
        try:
            async with host_client(kind) as client:
                source = str(source_registry if kind == "registry" else REPO / "plugins" / APPLE)
                installed = await client.post(
                    "/api/plugins/install",
                    headers=HOST_AUTH,
                    json={"kind": kind, "location": source, "plugin_id": APPLE},
                )
                assert installed.status_code == 201, installed.text
                enabled = await client.post(
                    API + "/enable",
                    headers=HOST_AUTH,
                    json={"fingerprint": installed.json()["fingerprint"]},
                )
                assert enabled.json()["status"] == "needs_config", enabled.text
                default_config = enabled.json()
                assert default_config["config"]["sync_mode"] == "webdav"
                assert set(default_config["missing"]) == {
                    "webdav_url", "webdav_username", "webdav_password"
                }
                assert (
                    await client.post(INGEST, headers=INGEST_AUTH)
                ).status_code == 503
                setup = await client.patch(
                    API + "/config",
                    headers=HOST_AUTH,
                    json={
                        "config": {
                            "ingest_token": TOKEN,
                            "sync_mode": "webhook",
                            "public_base_url": "https://health.example.test",
                            "goal_key": "weekly_running_km",
                            "goal_target_value": 20,
                        }
                    },
                )
                assert setup.status_code == 200, setup.text
                assert TOKEN not in setup.text
                check, = setup.json()["status_panel"]["checklist"]
                assert check["label"] == "高级版（直连推送）"
                assert check["detail"] == "直连推送通道已就绪"
                assert (
                    await client.post(
                        API + "/actions/save_fitness_goal", headers=HOST_AUTH
                    )
                ).json()["ok"]
                assert (
                    await client.get("/api/messages", headers=INGEST_AUTH)
                ).status_code == 401
                assert (await client.post(INGEST, headers=HOST_AUTH)).status_code == 401
                assert (
                    await client.post(
                        INGEST, headers=INGEST_AUTH, content=b"z" * 2097153
                    )
                ).status_code == 413
                for _ in range(7):
                    rejected = await client.post(
                        INGEST, headers=INGEST_AUTH, content=b"{bad"
                    )
                    assert (
                        rejected.status_code == 200 and rejected.json()["ok"] is False
                    )
                    rejected = await client.post(
                        INGEST, headers=INGEST_AUTH, json={"date": "no"}
                    )
                    assert (
                        rejected.status_code == 200 and rejected.json()["ok"] is False
                    )
                assert host.get(APPLE).failures == 0

                today = datetime.now(ZONE).date()
                payload = shortcut()
                payload["date"] = today.isoformat()
                payload["sleep"]["start_at"] = today.isoformat() + "T00:10:00+08:00"
                payload["sleep"]["end_at"] = today.isoformat() + "T07:40:00+08:00"
                payload["workouts"][0]["start_at"] = (
                    today.isoformat() + "T07:40:00+08:00"
                )
                payload["workouts"][0]["end_at"] = today.isoformat() + "T08:15:00+08:00"
                first = await client.post(INGEST, headers=INGEST_AUTH, json=payload)
                assert (
                    first.status_code == 200 and first.json()["metrics_upserted"] == 1
                ), first.text
                replay = await client.post(
                    INGEST, headers={"X-Plugin-Token": TOKEN}, json=payload
                )
                assert replay.json()["duplicate"]
                status = await client.get(API, headers=HOST_AUTH)
                assert (
                    TOKEN not in status.text
                    and "8420" in status.json()["status_panel"]["summary"]
                )
                assert (
                    status.json()["status_panel"]["access_url"]["url"]
                    == "https://health.example.test" + INGEST
                )

                headers = {"x-pa-safety-secret": get_approval_broker().hook_secret}
                discovery = await client.post(
                    INTERNAL_PLUGIN_PATH,
                    headers=headers,
                    json={"operation": "discover"},
                )
                names = {s["function"]["name"] for s in discovery.json()["schemas"]}
                assert {PREFIX + name for name in TOOLS} <= names
                assert max(map(len, names)) <= 64

                async def invoke(name, **args):
                    response = await client.post(
                        INTERNAL_PLUGIN_PATH,
                        headers=headers,
                        json={
                            "operation": "invoke",
                            "name": PREFIX + name,
                            "arguments": args,
                        },
                    )
                    assert response.status_code == 200, response.text
                    result = response.json()
                    assert result["ok"], result
                    assert result["_untrusted_external_data"] is True
                    return result["data"]

                summary = await invoke("health_get_summary", days=1)
                assert summary["totals"]["steps"] == 8420
                assert summary["daily"][0]["total_sleep_hours"] == 7.25
                assert (await invoke("health_list_workouts", workout_type="running"))[
                    "workouts"
                ][0]["distance_km"] == 6.2
                trends = await invoke(
                    "health_training_trends", granularity="week", periods=1
                )
                assert (
                    trends["periods"][0]["goal_progress_pct"]["weekly_running_km"] == 31
                )
                assert (
                    await invoke(
                        "health_training_trends", granularity="month", periods=2
                    )
                )["periods"][-1]["workouts"] == 1
                recovery = await invoke("health_recovery_analysis", days=1)
                assert recovery["training_load"]["high_intensity_workouts"] == 1
                assert recovery["sleep_stage_pct"]["deep_pct"] == 19.3
                assert (await invoke("health_manage_goals"))["goals"][0][
                    "target_value"
                ] == 20
                assert (await invoke("health_sync_status"))["sources"][0][
                    "successful"
                ] == 1

                history = await client.post(
                    INGEST + "?format=hae", headers=INGEST_AUTH, json=hae()
                )
                assert history.json()["ok"], history.text
                historical = await invoke(
                    "health_get_summary", end_date="2026-12-18", days=1
                )
                assert historical["totals"]["steps"] == 9000
                assert historical["daily"][0]["weight_kg"] == pytest.approx(68.03886)

                rotated = await client.post(
                    API + "/actions/generate_ingest_token", headers=HOST_AUTH
                )
                new_token = rotated.json()["data"]["ingest_token"]
                assert new_token not in rotated.json()["message"]
                assert len(new_token) >= 43 and new_token != TOKEN
                saved = await client.patch(
                    API + "/config",
                    headers=HOST_AUTH,
                    json={"config": {"ingest_token": new_token}},
                )
                assert saved.status_code == 200
                assert (
                    await client.post(INGEST, headers=INGEST_AUTH, json=payload)
                ).status_code == 401
                assert (
                    await client.post(
                        INGEST, headers={"X-Plugin-Token": new_token}, json=payload
                    )
                ).json()["duplicate"]
                for _ in range(60):
                    limited = await client.post(
                        INGEST, headers={"X-Plugin-Token": new_token}, json=payload
                    )
                    if limited.status_code == 429:
                        break
                assert limited.status_code == 429 and "Retry-After" in limited.headers
                assert approved
                assert (
                    await client.post(API + "/disable", headers=HOST_AUTH)
                ).status_code == 200
                assert (
                    await client.post(INGEST, headers=INGEST_AUTH, json=payload)
                ).status_code in {404, 409}
        finally:
            manager.set_host(previous)
            await host.close()

    asyncio.run(scenario())


def test_nullable_ingest_fields_and_calorie_units(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            day = "2026-12-18"
            sleep = {
                "sleep_day": None,
                "asleep": None,
                "core": 6,
                "deep": 1,
                "rem": None,
                "awake": None,
                "inBed": None,
            }
            for payload in (
                {
                    "date": day,
                    "timezone": None,
                    "metrics": None,
                    "workouts": None,
                    "sleep": sleep,
                },
                {
                    "date": day,
                    "sleep": None,
                    "metrics": {
                        "active_energy_kcal": {"qty": 450, "units": "Cal"},
                        "basal_energy_kcal": {"qty": 1500, "units": "cal"},
                        "steps": None,
                    },
                    "workouts": None,
                },
                {"data": {"metrics": None, "workouts": shortcut()["workouts"]}},
                {
                    "data": {
                        "workouts": None,
                        "metrics": [
                            {"name": "step_count", "data": None},
                            {
                                "name": "active_energy",
                                "units": "Calories",
                                "data": [
                                    {"date": f"{day} 06:00:00.123 +0800", "qty": 510},
                                ],
                            },
                        ],
                    }
                },
            ):
                result = await plugin.handle_webhook(req(payload))
                assert result["status"] == "ok" and result["skipped_count"] == 0
                if result["source"] == "shortcut" and result["metrics_upserted"]:
                    with plugin.store.connect() as db:
                        assert (
                            db.execute(
                                "SELECT active_energy_kcal FROM daily_metrics"
                            ).fetchone()[0]
                            == 450
                        )
            summary = await plugin.invoke_tool(
                "health_get_summary", {"end_date": day, "days": 1}
            )
            row = summary["daily"][0]
            assert row["total_sleep_hours"] == 7
            assert row["active_energy_kcal"] == 510
            assert row["basal_energy_kcal"] == 1.5
            for payload in (
                {"date": day, "workouts": False, "sleep": sleep},
                {"date": day, "metrics": [], "sleep": sleep},
                {"data": {"metrics": [], "workouts": {}}},
                {"data": {"metrics": [{"name": "step_count", "data": {}}]}},
                {"date": day, "sleep": sleep | {"asleep": False}},
            ):
                assert not (await plugin.handle_webhook(req(payload)))["ok"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_xml_stand_counts_unique_hours_and_ignores_minutes(root):
    def stand(hour, minute=0, status="Stood", day=18):
        return (
            '<Record type="HKCategoryTypeIdentifierAppleStandHour" '
            f'value="HKCategoryValueAppleStandHour{status}" '
            f'startDate="2026-12-{day} {hour:02}:{minute:02}:00.123 +0800"/>'
        )

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            stamp = "2026-12-18 06:00:00.123 +0800"
            result = await plugin.handle_webhook(
                req(
                    {
                        "data": {
                            "metrics": [
                                {
                                    "name": "apple_stand_time",
                                    "units": "min",
                                    "data": [{"date": stamp, "qty": 720}],
                                },
                                {
                                    "name": "apple_stand_hour",
                                    "units": "count",
                                    "data": [{"date": stamp, "qty": 3}],
                                },
                            ]
                        }
                    }
                )
            )
            assert result["status"] == "ok"
            with plugin.store.connect() as db:
                assert (
                    db.execute("SELECT stand_hours FROM daily_metrics").fetchone()[0]
                    == 3
                )

            path = root / "stands.xml"
            path.write_text(
                "<HealthData>"
                '<Record type="HKQuantityTypeIdentifierAppleStandTime" unit="min" '
                f'value="720" startDate="{stamp}"/>'
                '<Record type="HKQuantityTypeIdentifierAppleStandTime" unit="min" '
                'value="360" startDate="2026-12-21 06:00:00 +0800"/>'
                + stand(6)
                + stand(6, minute=12)
                + stand(6, status="Idle")
                + stand(7)
                + stand(8, status="Idle")
                + stand(8, status="Idle", day=19)
                + "".join(stand(hour, day=20) for hour in range(24))
                + "</HealthData>"
            )
            await host.configure(APPLE, {"import_path": str(path)}, [])
            await host.action(APPLE, "import_local_export")
            await plugin.import_task
            assert plugin.import_state["status"] == "ok"
            with plugin.store.connect() as db:
                assert dict(
                    db.execute("SELECT day,stand_hours FROM daily_metrics")
                ) == {
                    "2026-12-18": 2,
                    "2026-12-19": 0,
                    "2026-12-20": 24,
                }
        finally:
            await host.close()

    asyncio.run(scenario())


def test_sleep_nap_preserves_main_and_replacement_clears_stages(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            night = shortcut()["sleep"] | {"inBed": 7.6, "awake": 0.2}
            nap = {
                "start_at": "2026-12-18T13:00:00+08:00",
                "end_at": "2026-12-18T14:00:00+08:00",
                "total_hours": 1,
            }
            for sleep, expected in ((night, 1), (nap, 0)):
                result = await plugin.handle_webhook(
                    req({"date": "2026-12-18", "sleep": sleep})
                )
                assert result["sleep_upserted"] == expected
            with plugin.store.connect() as db:
                row = dict(db.execute("SELECT * FROM sleep_sessions").fetchone())
            assert row["total_sleep_hours"] == 7.25 and row["efficiency_pct"] == 95.39
            assert row["bedtime_at"] == night["start_at"]

            result = await plugin.handle_webhook(
                req(
                    {
                        "data": {
                            "metrics": [
                                {
                                    "name": "sleep_analysis",
                                    "data": [
                                        {
                                            "date": "2026-12-18T06:00:00+08:00",
                                            "totalSleep": 1,
                                            "deep": 0.25,
                                        },
                                        {
                                            "sleepStart": nap["start_at"],
                                            "sleepEnd": nap["end_at"],
                                            "totalSleep": 0.5,
                                        },
                                    ],
                                },
                            ]
                        }
                    }
                )
            )
            assert result["sleep_upserted"] == 1
            with plugin.store.connect() as db:
                row = dict(db.execute("SELECT * FROM sleep_sessions").fetchone())
            assert row["total_sleep_hours"] == 1 and row["deep_hours"] == 0.25
            assert all(
                row[key] is None
                for key in (
                    "bedtime_at",
                    "wakeup_at",
                    "core_hours",
                    "rem_hours",
                    "in_bed_hours",
                    "awake_hours",
                    "efficiency_pct",
                )
            )
            recovery = await plugin.invoke_tool(
                "health_recovery_analysis", {"days": 1, "end_date": "2026-12-18"}
            )
            assert recovery["sleep_stage_pct"] == {"deep_pct": 25}
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("kind", "distance"), [("cycling", 6.2), ("running", 0)])
def test_workout_replacement_clears_pace_and_metric_merge_handles_null(
    root, kind, distance
):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            run = shortcut()["workouts"][0] | {"id": "same-workout"}
            payload = {
                "date": "2026-12-18",
                "metrics": {"steps": 100},
                "workouts": [run],
            }
            assert (await plugin.handle_webhook(req(payload)))["ok"]
            with plugin.store.connect(write=True) as db:
                db.execute("UPDATE daily_metrics SET steps=NULL")
            payload["metrics"]["steps"] = 200
            assert (await plugin.handle_webhook(req(payload)))["ok"]
            result = await plugin.handle_webhook(
                req(
                    {
                        "data": {
                            "workouts": [
                                run | {"workout_type": kind, "distance_km": distance},
                            ]
                        }
                    }
                )
            )
            assert result["ok"]
            with plugin.store.connect() as db:
                assert (
                    db.execute("SELECT steps FROM daily_metrics").fetchone()[0] == 200
                )
                rows = list(
                    db.execute(
                        "SELECT workout_type,distance_km,avg_pace_sec_per_km FROM workouts"
                    )
                )
                assert [tuple(row) for row in rows] == [(kind, distance, None)]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_import_write_lock_is_retryable_without_host_failures(root, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", STRONG)

    async def scenario():
        host = await new_host(root)
        previous = manager.host()
        manager.set_host(host)
        entered, release = Event(), Event()
        between_chunks, resume = Event(), Event()
        try:
            plugin = await enable(host, APPLE)
            path = root / "export.xml"
            path.write_bytes(XML)
            await host.configure(
                APPLE,
                {
                    "import_path": str(path),
                    "ingest_token": TOKEN,
                    "sync_mode": "webhook",
                    "public_base_url": "https://health.example.test",
                },
                [],
            )
            export = importlib.import_module(
                plugin.__module__.rpartition(".")[0] + ".apple_export"
            )
            monkeypatch.setattr(export, "IMPORT_CHUNK_SIZE", 1)
            connect = plugin.store.connect
            event_loop_thread = get_ident()

            @contextmanager
            def tracked_connect(**kwargs):
                assert get_ident() != event_loop_thread, (
                    "status panel opened SQLite on the event loop"
                )
                pause = (
                    kwargs.get("write")
                    and kwargs.get("timeout") is None
                    and not entered.is_set()
                )
                with connect(**kwargs) as connection:
                    if pause:
                        entered.set()
                        assert release.wait(10)
                    yield connection
                if pause:
                    between_chunks.set()
                    assert resume.wait(10)

            monkeypatch.setattr(plugin.store, "connect", tracked_connect)
            async with host_client("local") as client:
                assert (await host.action(APPLE, "import_local_export"))["ok"]
                assert await asyncio.to_thread(entered.wait, 5)
                panel = await client.get(API, headers=HOST_AUTH)
                assert panel.status_code == 200
                status = panel.json()["status_panel"]
                assert status["badge"]["label"] == "待首次同步"
                assert "正在读取文件" in status["alerts"][0]["text"]
                for _ in range(7):
                    reply = await client.post(
                        INGEST, headers=INGEST_AUTH, json=shortcut()
                    )
                    assert reply.status_code == 200
                    assert reply.json() == {
                        "ok": False,
                        "retryable": True,
                        "status": "database_busy",
                        "error": "健康数据库写入繁忙，请稍后重试",
                    }
                assert host.get(APPLE).failures == 0

                release.set()
                assert await asyncio.to_thread(between_chunks.wait, 5)
                reply = await client.post(INGEST, headers=INGEST_AUTH, json=shortcut())
                assert reply.status_code == 200 and reply.json()["ok"]
                webhook_success = plugin.last_success
                assert webhook_success in plugin.get_status_panel()["summary"]

                resume.set()
                await plugin.import_task
                assert plugin.import_state["status"] == "ok"
                assert plugin.last_success > webhook_success
                assert plugin.last_success in plugin.get_status_panel()["summary"]
                result = await plugin.invoke_tool("health_sync_status", {})
                assert {
                    row["source_type"]: row["successful"] for row in result["sources"]
                } == {
                    "export_xml": 1,
                    "shortcut": 1,
                }
        finally:
            release.set()
            resume.set()
            manager.set_host(previous)
            await host.close()

    asyncio.run(scenario())


def test_interrupted_history_replays_committed_chunks_and_contains_unexpected_error(
    root, monkeypatch
):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            export = importlib.import_module(
                plugin.__module__.rpartition(".")[0] + ".apple_export"
            )
            path = root / "export.xml"
            path.write_bytes(XML)
            await host.configure(APPLE, {"import_path": str(path)}, [])
            monkeypatch.setattr(export, "IMPORT_CHUNK_SIZE", 1)
            connect = plugin.store.connect
            writes = 0
            invalidations = []

            def invalidate():
                with connect() as db:
                    invalidations.append(
                        db.execute("SELECT COUNT(*) FROM workouts").fetchone()[0]
                    )

            monkeypatch.setattr(
                plugin.ctx, "invalidate_digest_cache", invalidate, raising=False
            )

            @contextmanager
            def fail_second_write(**kwargs):
                nonlocal writes
                with connect(**kwargs) as connection:
                    yield connection
                    if kwargs.get("write"):
                        writes += 1
                        if writes == 2:
                            raise TypeError("unexpected import error")

            with monkeypatch.context() as patch:
                patch.setattr(plugin.store, "connect", fail_second_write)
                assert (await host.action(APPLE, "import_local_export"))["ok"]
                await plugin.import_task
            assert plugin.import_state["status"] == "error"
            assert "unexpected import error" not in plugin.import_state["error"]
            assert plugin.last_success is None
            assert invalidations == [0]
            with connect() as db:
                assert (
                    db.execute("SELECT steps FROM daily_metrics").fetchone()[0] == 750
                )
                assert (
                    db.execute("SELECT COUNT(*) FROM ingest_batches").fetchone()[0] == 0
                )

            assert (await host.action(APPLE, "import_local_export"))["ok"]
            await plugin.import_task
            assert plugin.import_state["status"] == "ok"
            assert invalidations == [0, 1]
            assert plugin.last_success == plugin.store.last_success()
            assert plugin.last_success in plugin.get_status_panel()["summary"]
            with connect() as db:
                assert (
                    db.execute("SELECT steps FROM daily_metrics").fetchone()[0] == 750
                )
                assert db.execute("SELECT COUNT(*) FROM workouts").fetchone()[0] == 1

            with monkeypatch.context() as patch:
                patch.setattr(
                    plugin.ctx,
                    "config",
                    dict(plugin.ctx.config)
                    | {
                        "public_base_url": "https:///missing-host",
                    },
                )
                assert "access_url" not in plugin.get_status_panel()

            last_success = plugin.last_success
            await host.enable(APPLE, False)
            await host.enable(APPLE, True)
            reloaded = host.get(APPLE).instance
            assert reloaded is not plugin
            assert reloaded.last_success == last_success
            assert last_success in reloaded.get_status_panel()["summary"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_bounded_xml_handles_byte_at_a_time_reads(root):
    class ShortReader(io.BytesIO):
        def read(self, size):
            return super().read(min(size, 1))

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            export = importlib.import_module(
                plugin.__module__.rpartition(".")[0] + ".apple_export"
            )
            reader = export.BoundedXML(ShortReader(XML), Event())
            result = b"".join(iter(lambda: reader.read(16 * 1024), b""))
            assert result == XML
            assert reader.digest.hexdigest() == hashlib.sha256(XML).hexdigest()
            assert reader.size == len(XML)
        finally:
            await host.close()

    asyncio.run(scenario())


def test_sleep_efficiency_fallback_when_in_bed_missing_or_zero(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            cases = [
                # in_bed missing, awake present -> 7.2 / (7.2 + 0.8) = 90.0%
                (
                    "2026-12-10",
                    {
                        "total_hours": 7.2,
                        "awake_hours": 0.8,
                        "deep_hours": 1.5,
                        "rem_hours": 1.8,
                    },
                    90.0,
                ),
                # in_bed == 0, awake present -> 6.5 / (6.5 + 0.5) = 92.86%
                (
                    "2026-12-11",
                    {
                        "total_hours": 6.5,
                        "in_bed_hours": 0,
                        "awake_hours": 0.5,
                    },
                    92.86,
                ),
                # in_bed present and >= total -> 7.5 / 8.0 = 93.75% (not fallback)
                (
                    "2026-12-12",
                    {
                        "total_hours": 7.5,
                        "in_bed_hours": 8.0,
                        "awake_hours": 0.2,
                    },
                    93.75,
                ),
                # in_bed missing and awake missing -> None
                (
                    "2026-12-13",
                    {
                        "total_hours": 7.0,
                    },
                    None,
                ),
                # in_bed == 0 and awake == 0 and total == 0 -> None (no div by zero)
                (
                    "2026-12-14",
                    {
                        "total_hours": 0,
                        "in_bed_hours": 0,
                        "awake_hours": 0,
                    },
                    None,
                ),
            ]
            for day, sleep_row, expected in cases:
                res = await plugin.handle_webhook(req({"date": day, "sleep": sleep_row}))
                assert res["ok"] and res["sleep_upserted"] == 1
                with plugin.store.connect() as db:
                    eff = db.execute(
                        "SELECT efficiency_pct FROM sleep_sessions WHERE sleep_day=?",
                        (day,),
                    ).fetchone()[0]
                assert eff == expected, (day, eff, expected)
        finally:
            await host.close()

    asyncio.run(scenario())


def test_deterministic_analytics_full_baseline_acwr_and_early_warnings(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            # Populate 30 days of baseline metrics, sleep and workouts ending 2026-12-20
            from datetime import date, timedelta

            end_day = date(2026, 12, 20)
            for offset in range(32, -1, -1):
                day = end_day - timedelta(days=offset)
                day_str = day.isoformat()
                prev_str = (day - timedelta(days=1)).isoformat()
                # Last 2 days simulate an illness/overtraining anomaly spike
                is_anomaly = offset in (0, 1)
                rhr = 68.0 if is_anomaly else 55.0 + (offset % 3) * 0.5
                hrv = 28.0 if is_anomaly else 62.0 + (offset % 4) * 2.0
                resp = 18.8 if is_anomaly else 14.0 + (offset % 3) * 0.3
                spo2 = 94.5 if is_anomaly else 98.2 + (offset % 2) * 0.3

                # Varying bedtime across midnight (23:30..00:15)
                bed_hour = "23:30:00" if offset % 2 == 0 else "00:10:00"
                bed_day = prev_str if offset % 2 == 0 else day_str
                sleep_hours = 6.0 if is_anomaly else 7.2
                payload = {
                    "schema": "neko_simple_v1",
                    "date": day_str,
                    "timezone": "Asia/Shanghai",
                    "metrics": {
                        "steps": 8000,
                        "resting_heart_rate": rhr,
                        "hrv_ms": hrv,
                        "respiratory_rate": resp,
                        "spo2_pct": spo2,
                    },
                    "sleep": {
                        "start_at": f"{bed_day}T{bed_hour}+08:00",
                        "end_at": f"{day_str}T07:10:00+08:00",
                        "total_hours": sleep_hours,
                        "deep_hours": 1.3,
                        "core_hours": 3.8,
                        "rem_hours": 1.4,
                        "awake_hours": 0.4,
                    },
                    "workouts": [],
                }
                if offset % 2 == 0 or offset == 1:
                    duration = 3600 if offset <= 3 else 1800
                    payload["workouts"].append(
                        {
                            "workout_type": "running",
                            "start_at": f"{day_str}T07:30:00+08:00",
                            "end_at": f"{day_str}T08:30:00+08:00",
                            "duration_sec": duration,
                            "distance_km": 8.0 if duration == 3600 else 4.0,
                            "active_energy_kcal": 450,
                            "avg_heart_rate": 162 if offset <= 3 else 142,
                            "max_heart_rate": 178,
                        }
                    )
                res = await plugin.handle_webhook(req(payload))
                assert res["ok"], res

            # Recovery analysis
            rec = await plugin.invoke_tool(
                "health_recovery_analysis", {"days": 7, "end_date": end_day.isoformat()}
            )
            # Backward-compatible keys remain
            for key in (
                "start_date",
                "end_date",
                "average",
                "sleep_stage_pct",
                "change_from_baseline",
                "training_load",
                "recovery_score",
                "note",
            ):
                assert key in rec

            # 1) 30d rolling baseline Z-scores
            bz = rec["baseline_zscores"]
            assert bz["window_days"] == 30
            assert bz["confidence"] == "high"
            assert set(bz["metrics"]) == {
                "ln_hrv",
                "resting_heart_rate",
                "respiratory_rate",
            }
            assert bz["metrics"]["ln_hrv"]["z_score"] <= -1.5
            assert bz["metrics"]["resting_heart_rate"]["z_score"] >= 1.5
            assert bz["metrics"]["respiratory_rate"]["z_score"] >= 1.0

            # 2) Explainable 4-factor readiness
            rd = rec["readiness"]
            assert rd["score"] == rec["recovery_score"]
            assert 0 <= rd["score"] <= 100
            assert rd["band"] in {"green", "yellow", "red"}
            assert rd["confidence"] == "high"
            assert set(rd["components"]) == {
                "sleep",
                "ln_hrv",
                "resting_heart_rate",
                "training_load",
            }
            assert round(
                sum(c["effective_weight"] for c in rd["components"].values()), 4
            ) == 1.0

            # 3) 7d cumulative sleep debt & bedtime variability across midnight
            sd = rec["sleep_debt"]
            assert sd["nights_recorded"] == 7
            assert sd["sleep_debt_7d_hours"] > 0
            assert sd["avg_efficiency_pct_7d"] is not None
            # Alternating 23:30 (-30) and 00:10 (+10) -> stdev around ~21 min (not ~700 min!)
            assert 10.0 <= sd["bedtime_variability_min"] <= 30.0

            # 4) Simplified TRIMP + 7d/28d EWMA ACWR
            acwr = rec["training_load_acwr"]
            assert acwr["mode"] == "ewma_acwr"
            assert acwr["confidence"] == "high"
            assert acwr["acwr"] is not None and acwr["acwr"] > 1.0
            assert acwr["acute_load_ewma_7d"] > 0 and acwr["chronic_load_ewma_28d"] > 0

            # 5) 3-signal early anomaly warning
            ew = rec["early_warnings"]
            assert ew["status"] == "elevated_alert"
            assert ew["triggered_count"] >= 3
            assert ew["confidence"] == "high"

            # Training trends also exposes TRIMP and ACWR while keeping legacy fields
            tr = await plugin.invoke_tool(
                "health_training_trends", {"granularity": "week", "periods": 4}
            )
            assert tr["granularity"] == "week" and len(tr["periods"]) == 4
            assert "training_load_acwr" in tr
            assert "confidence" in tr and "missing_factors" in tr
            assert all("trimp" in period for period in tr["periods"])
        finally:
            await host.close()

    asyncio.run(scenario())


def test_deterministic_analytics_graceful_degradation_short_history(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            from datetime import date, timedelta

            # Only 6 days of data, missing HRV and respiratory_rate, <21 days workouts
            end_day = date(2026, 12, 20)
            for offset in range(5, -1, -1):
                day = (end_day - timedelta(days=offset)).isoformat()
                payload = {
                    "schema": "neko_simple_v1",
                    "date": day,
                    "timezone": "Asia/Shanghai",
                    "metrics": {
                        "steps": 6000,
                        "resting_heart_rate": 58.0 + offset * 0.5,
                    },
                    "sleep": {
                        "total_hours": 7.0,
                        "awake_hours": 0.5,
                    },
                    "workouts": [
                        {
                            "workout_type": "walking",
                            "start_at": f"{day}T18:00:00+08:00",
                            "end_at": f"{day}T18:30:00+08:00",
                            "duration_sec": 1800,
                        }
                    ],
                }
                assert (await plugin.handle_webhook(req(payload)))["ok"]

            rec = await plugin.invoke_tool(
                "health_recovery_analysis", {"days": 7, "end_date": end_day.isoformat()}
            )
            # Baseline falls back to 7-day window with low confidence
            bz = rec["baseline_zscores"]
            assert bz["window_days"] == 7
            assert bz["confidence"] == "low"
            assert "ln_hrv" in bz["missing_factors"]
            assert "respiratory_rate" in bz["missing_factors"]
            assert "resting_heart_rate" in bz["metrics"]

            # Readiness renormalizes weights without ln_hrv
            rd = rec["readiness"]
            assert "ln_hrv" in rd["missing_factors"]
            assert set(rd["components"]) == {
                "sleep",
                "resting_heart_rate",
                "training_load",
            }
            assert abs(
                sum(c["effective_weight"] for c in rd["components"].values()) - 1.0
            ) < 1e-3
            assert rd["confidence"] == "low"

            # ACWR falls back to 7d duration mode because history < 21d
            acwr = rec["training_load_acwr"]
            assert acwr["mode"] == "duration_7d_fallback"
            assert acwr["acwr"] is None
            assert acwr["duration_7d_min"] == 180.0
            assert "workout_history_21d" in acwr["missing_factors"]
            assert acwr["confidence"] == "low"

            # Sleep debt computes debt and fallback efficiency, flags missing bedtime_at
            sd = rec["sleep_debt"]
            assert sd["sleep_debt_7d_hours"] == 3.0
            assert sd["avg_efficiency_pct_7d"] == 93.33
            assert sd["bedtime_variability_min"] is None
            assert "bedtime_at_samples" in sd["missing_factors"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_shortcut_default_url_and_skill_files_valid(root):
    from backend.knowledge.skills import validate

    manifest = json.loads(
        (REPO / "plugins" / APPLE / "plugin.json").read_text(encoding="utf8")
    )
    default_url = manifest["config_schema"]["properties"]["shortcut_install_url"][
        "default"
    ]
    assert (
        default_url
        == "https://www.icloud.com/shortcuts/964ae16fddc2493496b65bbef2d4d562"
    )
    assert manifest["min_pa_version"] == "1.5.0"
    assert {"skills", "views", "digest"} <= set(manifest["capabilities"])
    assert [s["slug"] for s in manifest["bundled_skills"]] == [
        "health-daily-coach",
        "health-weekly-review",
    ]

    webdav_doc = (REPO / "plugins" / APPLE / "docs/webdav.md").read_text(
        encoding="utf8"
    )
    assert default_url in webdav_doc
    assert "1.json" in webdav_doc and "workouts-1.json" in webdav_doc

    for slug in ("health-daily-coach", "health-weekly-review"):
        path = REPO / "plugins" / APPLE / "skills" / f"{slug}.md"
        raw = path.read_text(encoding="utf8")
        assert len(raw.encode("utf8")) <= 16384
        first, body = raw.split("\n", 1)
        assert first.startswith("<!-- ") and first.endswith(" -->")
        meta = json.loads(first[5:-4])
        validate(meta["title"], meta["trigger"], meta["executor"], body)
        assert "非医疗" in body


def test_manifest_skills_and_host_loading(root):
    from backend.plugins.manifest import load_manifest

    pkg = REPO / "plugins" / APPLE
    manifest = load_manifest(pkg)
    assert manifest["min_pa_version"] == "1.5.0"
    assert {"skills", "views", "digest"} <= set(manifest["capabilities"])
    assert manifest["schema_version"] == "2.0"
    assert "briefing" not in manifest and "hooks" not in manifest
    assert set(manifest["digest"]["scopes"]) == {"daily", "weekly", "dreaming"}
    assert manifest["digest"]["scopes"]["dreaming"]["sensitivity"] == "personal"
    assert manifest["digest"]["scopes"]["dreaming"]["enabled_by_default"] is False
    view_map = {v["id"]: v for v in manifest["views"]}
    assert set(view_map) == {"daily_dashboard", "sleep_chronobiology"}
    assert view_map["daily_dashboard"]["mode"] == "declarative"
    assert view_map["daily_dashboard"]["default_live_render"] is True
    assert view_map["daily_dashboard"]["quick_entry"]["enabled"] is True
    assert view_map["sleep_chronobiology"]["mode"] == "sandbox_html"
    assert view_map["sleep_chronobiology"]["default_live_render"] is False
    assert view_map["sleep_chronobiology"]["quick_entry"] is False

    async def scenario():
        host = await new_host(root)
        try:
            await enable(host, APPLE)
            await host.configure(
                APPLE,
                {
                    "sync_mode": "webhook",
                    "public_base_url": "https://health.example.test",
                    "ingest_token": TOKEN,
                },
                [],
            )
            skills = host.skills()
            assert f"{APPLE}:health-daily-coach" in skills
            assert f"{APPLE}:health-weekly-review" in skills
            views_meta = host.package_views_view(host.get(APPLE))
            by_id = {v["id"]: v for v in views_meta}
            assert by_id["daily_dashboard"]["live_render"] is True
            assert by_id["daily_dashboard"]["quick_entry_active"] is True
            assert by_id["sleep_chronobiology"]["live_render"] is False
            assert by_id["sleep_chronobiology"]["quick_entry_active"] is False
        finally:
            await host.close()

    asyncio.run(scenario())


def test_digest_daily_weekly_and_dreaming_empty_and_populated(root):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            await host.configure(
                APPLE,
                {
                    "sync_mode": "webhook",
                    "public_base_url": "https://health.example.test",
                    "ingest_token": TOKEN,
                },
                [],
            )

            daily_req = DigestRequest(
                "daily", "2026-12-20", "2026-12-19", "2026-12-19",
                "Asia/Shanghai", include_facts=True,
            )

            async def daily_sections():
                return await host.collect_briefing_sections(
                    period_type="daily",
                    period_key="2026-12-20",
                    start_date="2026-12-19",
                    end_date="2026-12-19",
                    timezone_name="Asia/Shanghai",
                    plugin_id=APPLE,
                    base_date="2026-12-20",
                )

            daily_empty = await daily_sections()
            assert len(daily_empty) == 1
            assert daily_empty[0]["status"] == "empty"
            assert daily_empty[0]["icon"] == "heart-pulse"
            assert daily_empty[0]["sparkline"] is None
            assert daily_empty[0]["detail_view"]["view_id"] == "daily_dashboard"

            weekly_empty = await host.collect_briefing_sections(
                period_type="weekly",
                period_key="2026-W51",
                start_date="2026-12-14",
                end_date="2026-12-20",
                timezone_name="Asia/Shanghai",
                plugin_id=APPLE,
            )
            assert len(weekly_empty) == 1
            assert weekly_empty[0]["status"] == "empty"
            assert weekly_empty[0]["icon"] == "activity"
            assert weekly_empty[0]["sparkline"] is None

            dream = DigestRequest("dreaming", "2026-12-21", "2026-12-20", "2026-12-20",
                                  "Asia/Shanghai", include_facts=True)
            assert await plugin.collect_digest(dream) is None

            # Populate 25 days of realistic metrics, sleep & workouts + goals
            plugin.store.goal("set", "weekly_workouts", 4)
            plugin.store.goal("set", "weekly_running_km", 20)
            end_day = date(2026, 12, 20)
            for offset in range(24, -1, -1):
                d = end_day - timedelta(days=offset)
                day = d.isoformat()
                prev_day = (d - timedelta(days=1)).isoformat()
                payload = {
                    "schema": "neko_simple_v1",
                    "date": day,
                    "timezone": "Asia/Shanghai",
                    "metrics": {
                        "steps": 8500 + (offset % 5) * 400,
                        "resting_heart_rate": 55.0 + (offset % 3) * 0.5,
                        "hrv_ms": 72.0 if offset == 0 else 62.0 + (offset % 4) * 2.0,
                        "respiratory_rate": 14.5,
                    },
                    "sleep": {
                        "start_at": f"{prev_day}T23:20:00+08:00",
                        "end_at": f"{day}T06:55:00+08:00",
                        "total_hours": {0: 6.8, 1: 10.2}.get(offset, 7.3),
                        "deep_hours": 1.5,
                        "core_hours": 4.2,
                        "rem_hours": 1.6,
                        "awake_hours": 0.3,
                    },
                    "workouts": (
                        [
                            {
                                "workout_type": "running",
                                "start_at": f"{day}T07:30:00+08:00",
                                "end_at": f"{day}T08:05:00+08:00",
                                "duration_sec": 2520 if offset == 1 else 2100,
                                "distance_km": 6.0,
                                "active_energy_kcal": 410,
                                "avg_heart_rate": 152,
                            }
                        ]
                        if offset % 2 == 0 or offset == 1
                        else []
                    ),
                }
                if offset == 0:
                    morning_sleep = payload.pop("sleep")
                if offset == 3:
                    payload.pop("sleep")
                assert (await plugin.handle_webhook(req(payload)))["ok"]

            fallback, = await daily_sections()
            assert fallback["status"] == "ok"
            assert "昨晚睡眠待同步" in fallback["subtitle"]
            assert "上次睡眠（12-19 醒来）" in fallback["subtitle"]
            assert "恢复回顾（12-19）" in fallback["subtitle"]
            assert "昨日活动（12-19）" in fallback["subtitle"]
            assert fallback["detail_view"]["params"]["date"] == "2026-12-19"
            fallback_metrics = {metric["label"]: metric["value"] for metric in fallback["metrics"]}
            assert fallback_metrics["睡眠"] == "10.2h"
            assert fallback_metrics["心率变异性"] == "64 ms"
            assert any("静息心率 56 bpm" in h for h in fallback["highlights"])
            raw_trend = (await plugin.collect_digest(daily_req)).sparkline
            assert {key: raw_trend[key] for key in ("values", "dates")} == {
                "values": [7.3] * 5 + [10.2],
                "dates": [f"2026-12-{day}" for day in (13, 14, 15, 16, 18, 19)],
            }

            assert (await plugin.handle_webhook(req({**payload, "sleep": morning_sleep})))["ok"]
            sec, = await daily_sections()
            assert sec["status"] == "ok"
            assert "昨晚睡眠（12-20 醒来）" in sec["subtitle"]
            assert "今晨恢复（12-20）" in sec["subtitle"]
            assert "昨日活动（12-19）" in sec["subtitle"]
            assert sec["detail_view"]["view_id"] == "daily_dashboard"
            assert sec["detail_view"]["params"]["date"] == "2026-12-20"
            metrics = {metric["label"]: metric["value"] for metric in sec["metrics"]}
            assert metrics["睡眠"] == "6.8h"
            assert metrics["心率变异性"] == "72 ms"
            hrv, = (metric for metric in sec["metrics"] if metric["label"] == "心率变异性")
            assert hrv["delta"] == "明显高于平时"
            assert metrics["步数"] == fallback_metrics["步数"] == "8,900"
            assert any("静息心率 55 bpm" in h for h in sec["highlights"])
            assert any("合计 42 分钟" in h for h in sec["highlights"])
            assert sec["icon"] == "heart-pulse"
            expected_dates = [f"2026-12-{day}" for day in (14, 15, 16, 18, 19, 20)]
            raw_trend = (await plugin.collect_digest(daily_req)).sparkline
            assert {key: raw_trend[key] for key in ("values", "dates")} == {
                "values": [7.3] * 4 + [10.2, 6.8],
                "dates": expected_dates,
            }
            for day, values in (("2026-12-19", fallback_metrics), ("2026-12-20", metrics)):
                recovery = await plugin.invoke_tool(
                    "health_recovery_analysis", {"days": 1, "end_date": day}
                )
                assert values["恢复度"] == f"{recovery['recovery_score']} 分"

            # Populated weekly briefing
            weekly = await host.collect_briefing_sections(
                period_type="weekly",
                period_key="2026-W51",
                start_date="2026-12-14",
                end_date="2026-12-20",
                timezone_name="Asia/Shanghai",
                plugin_id=APPLE,
            )
            assert len(weekly) == 1
            wsec = weekly[0]
            assert wsec["status"] == "ok"
            assert wsec["icon"] == "activity"
            week_req = replace(dream, scope="weekly", period_key="2026-W51", start_date="2026-12-14")
            assert (await plugin.collect_digest(week_req)).sparkline == {
                "label": "本周每日睡眠时长",
                "values": [7.3] * 4 + [10.2, 6.8],
                "dates": expected_dates,
                "unit": "小时",
            }
            assert "本周" in wsec["title"] or "每周" in wsec["title"]
            assert any("目标进度" in h for h in wsec["highlights"])
            load, = (metric for metric in wsec["metrics"] if metric["label"] == "近期训练负荷比")
            assert re.fullmatch(r"平时的 \d+\.\d{2} 倍", load["value"])
            assert "近期训练负荷约为平时的" in wsec["summary"]
            assert any("下周建议" in h for h in wsec["highlights"])
            assert wsec["detail_view"]["view_id"] == "daily_dashboard"
            assert "facts" not in wsec and "facts" not in sec

            expected = {"sleep-debt-7d", "hrv-baseline", "resting-hr-baseline", "training-load-acwr"}
            for request in (daily_req, week_req, dream):
                card = await plugin.collect_digest(request)
                assert isinstance(card, DigestItem)
                assert {fact.fact_id for fact in card.facts} == expected
                assert card.facts == (await plugin.collect_digest(request)).facts
                assert sum(len(fact.text) for fact in card.facts) <= request.max_fact_chars
                for fact in card.facts:
                    assert isinstance(fact, DigestFact)
                    assert fact.domain == "health" and fact.sensitivity == "personal"
                    assert re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,63}", fact.fact_id)
                    assert 0 < len(fact.text) <= 120 and "建议" not in fact.text and "\n" not in fact.text
                    assert fact.as_of == "2026-12-20"
                limited = await plugin.collect_digest(replace(request, max_fact_chars=50))
                assert 0 < sum(len(fact.text) for fact in limited.facts) <= 50
            assert not (await plugin.collect_digest(replace(daily_req, include_facts=False))).facts
            assert await plugin.collect_digest(replace(dream, include_facts=False)) is None
            assert await plugin.collect_digest(replace(dream, max_fact_chars=0)) is None
            assert await plugin.collect_digest(replace(daily_req, max_items=0)) is None

            assert await dreaming._collect_plugin_dreaming_facts(host, dream) == []
            await host.update_host_preferences(APPLE, {"digest": {"dreaming_enabled": True}})
            signal, = await dreaming._collect_plugin_dreaming_facts(host, dream)
            assert signal["plugin_id"] == APPLE and signal["sensitivity"] == "personal"
            assert {fact["fact_id"] for fact in signal["facts"]} == expected
        finally:
            await host.close()

    asyncio.run(scenario())


def test_v050_views_render_and_tool_ui_view(root):
    import re
    from datetime import date, timedelta

    from backend.plugins.manifest import MAX_VIEW_HTML_BYTES

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            await host.configure(
                APPLE,
                {
                    "sync_mode": "webhook",
                    "public_base_url": "https://health.example.test",
                    "ingest_token": TOKEN,
                },
                [],
            )

            # Empty views return clean empty status
            empty_dash = await host.render_view(
                APPLE, "daily_dashboard", {"date": "2026-12-20", "days": 7}
            )
            assert empty_dash["status"] == "empty"
            assert empty_dash["mode"] == "declarative"

            empty_chrono = await host.render_view(
                APPLE, "sleep_chronobiology", {"end_date": "2026-12-20", "days": 14}
            )
            assert empty_chrono["status"] == "empty"
            assert empty_chrono["mode"] == "sandbox_html"

            # Populate 18 days of sleep & metrics
            end_day = date(2026, 12, 20)
            for offset in range(17, -1, -1):
                d = end_day - timedelta(days=offset)
                day = d.isoformat()
                prev_day = (d - timedelta(days=1)).isoformat()
                payload = {
                    "schema": "neko_simple_v1",
                    "date": day,
                    "timezone": "Asia/Shanghai",
                    "metrics": {
                        "steps": 9000 + offset * 100,
                        "resting_heart_rate": 56.0,
                        "hrv_ms": 65.0 + (offset % 5),
                    },
                    "sleep": {
                        "start_at": f"{prev_day}T23:15:00+08:00",
                        "end_at": f"{day}T06:50:00+08:00",
                        "total_hours": 7.4,
                        "deep_hours": 1.6,
                        "core_hours": 4.1,
                        "rem_hours": 1.7,
                        "awake_hours": 0.2,
                    },
                }
                assert (await plugin.handle_webhook(req(payload)))["ok"]

            # Mode A: daily_dashboard declarative blocks
            dash = await host.render_view(
                APPLE,
                "daily_dashboard",
                {"date": "2026-12-20", "days": 7},
                theme="dark",
                viewport="desktop",
                surface="chat_card",
            )
            assert dash["status"] == "ok"
            assert dash["mode"] == "declarative"
            block_types = [b["type"] for b in dash["spec"]["blocks"]]
            assert "kpi_grid" in block_types
            has_stacked_bars = "stacked_bars" in getattr(neko_plugin_sdk, "VIEW_DECLARATIVE_BLOCKS", ())
            assert ("stacked_bars" if has_stacked_bars else "stacked_bar") in block_types
            assert "bar_line_chart" in block_types
            assert "alert_list" in block_types
            assert dash["fallback_markdown"]

            # Mode B: sleep_chronobiology sandbox_html strict offline compliance
            chrono = await host.render_view(
                APPLE,
                "sleep_chronobiology",
                {"end_date": "2026-12-20", "days": 21},
                theme="dark",
                viewport="mobile",
                surface="briefing_drawer",
            )
            assert chrono["status"] == "ok"
            assert chrono["mode"] == "sandbox_html"
            raw_html = chrono["html"]
            assert 0 < len(raw_html.encode("utf-8")) < MAX_VIEW_HTML_BYTES
            assert not re.search(
                r"<\s*(?:meta|base|iframe|frame|frameset|object|embed|applet|link)\b",
                raw_html,
                re.IGNORECASE,
            )
            # Only the standard SVG XML namespace URI is allowed; zero external links/resources
            stripped_ns = raw_html.replace("http://www.w3.org/2000/svg", "")
            assert "http://" not in stripped_ns and "https://" not in stripped_ns
            assert "var(--neko-" in raw_html
            assert "neko:resize" in raw_html
            assert chrono["fallback_markdown"]

            # Tool returns attach _ui_view pointing to daily_dashboard
            s_res = await plugin.invoke_tool(
                "health_get_summary", {"days": 7, "end_date": "2026-12-20"}
            )
            assert s_res["ok"]
            assert s_res["_ui_view"]["view_id"] == "daily_dashboard"
            assert s_res["_ui_view"]["params"]["date"] == "2026-12-20"
            assert s_res["_ui_view"]["params"]["days"] == 7

            r_res = await plugin.invoke_tool(
                "health_recovery_analysis", {"days": 7, "end_date": "2026-12-20"}
            )
            assert r_res["ok"]
            assert r_res["_ui_view"]["view_id"] == "daily_dashboard"
            assert r_res["_ui_view"]["params"]["date"] == "2026-12-20"

            # Verify host resolves tool _ui_view into a rendered card (off event loop thread)
            resolved = await asyncio.to_thread(
                host.resolve_tool_ui_view_sync,
                host.get(APPLE),
                s_res["_ui_view"],
            )
            assert resolved is not None
            assert resolved["view_id"] == "daily_dashboard"
            assert resolved["rendered"] is True
            assert resolved["status"] == "ok"
        finally:
            await host.close()

    asyncio.run(scenario())


def test_import_and_network_boundaries(root, caplog):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, APPLE)
            for field, value in [
                ("import_path", str(root / ".." / "private.xml")),
                ("import_path", "relative.xml"),
                ("webdav_url", "https://dav.jianguoyun.com.other.example/"),
                ("public_base_url", "https://health.example:"),
                ("public_base_url", "https://" + "a." * 126 + "cn"),
                ("public_base_url", "https://127.0.0.1"),
                ("public_base_url", "https://health.example:8080"),
                ("public_base_url", "https://health.example@evil.example"),
            ]:
                with pytest.raises(ValueError):
                    mode = "webhook" if field == "public_base_url" else "webdav"
                    plugin.validate_config(
                        dict(plugin.ctx.config, sync_mode=mode, **{field: value})
                    )
            plugin.validate_config(
                dict(
                    plugin.ctx.config,
                    sync_mode="webhook",
                    public_base_url="https://health.xn--fiqs8s",
                )
            )
            secret = "sensitive-test-marker"
            (root / "actual").mkdir()
            (root / "actual" / (secret + ".xml")).write_bytes(XML)
            (root / "alias").symlink_to(root / "actual", target_is_directory=True)
            with caplog.at_level("INFO"):
                await host.configure(
                    APPLE, {"import_path": str(root / "alias" / (secret + ".xml"))}, []
                )
                await host.action(APPLE, "import_local_export")
                await plugin.import_task
            assert plugin.import_state["status"] == "error"
            assert secret not in caplog.text + str(plugin.import_state)
        finally:
            await host.close()

    asyncio.run(scenario())
