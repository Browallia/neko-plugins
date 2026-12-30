"""Integration tests for neko-plugin-android-health (sync, imports, analytics, digests and views)."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import importlib
import json
import os
import sqlite3
import threading
import zipfile
from contextlib import asynccontextmanager, closing
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import pytest
from conftest import REPO, STRONG, enable, mock_outbound, new_host

from backend import app as web
from backend.plugins import manager
from neko_plugin_sdk import DigestRequest, ViewRenderContext, WebhookRequest

HEALTH = "neko-plugin-android-health"
INGEST = f"/api/plugins/{HEALTH}/webhooks/ingest"
TOKEN = "android-health-test-upload-2026"
DAY = "2026-12-18"
NEXT_DAY = "2026-12-19"
WINDOW = {"startTime": f"{DAY}T08:00:00", "endTime": f"{DAY}T09:00:00+08:00"}
STEPS = {"recordType": "StepsRecord", **WINDOW, "count": 100}
ENERGY = {"recordType": "ActiveCaloriesBurnedRecord", **WINDOW, "energy": 100}
NIGHT = {"recordType": "SleepSessionRecord", "startTime": f"{DAY}T00:00:00", "endTime": f"{DAY}T07:00:00+08:00"}
MIXED = {
    "records": [
        STEPS, ENERGY, NIGHT,
        {"recordType": "ExerciseSessionRecord", **WINDOW, "exerciseType": "running"},
    ]
}
MALFORMED = [
    ({"days": {}}, "days"),
    ({"days": [{"date": DAY, "steps": 42}, None]}, "days"),
    ({"records": 1}, "records"),
    ({"records": [STEPS, []]}, "records"),
    ({"records": [{**STEPS, "metadata": []}]}, "metadata"),
    ({"records": [{**NIGHT, "stages": {}}]}, "stages"),
    ({"records": [{**NIGHT, "stages": [1]}]}, "stages"),
    ({"records": [{**NIGHT, "endTime": {}}]}, "时间戳"),
    ({"records": [{**ENERGY, "energy": []}]}, "energy"),
    ({"date": DAY, "steps": 42, "workouts": {}}, "workouts"),
    ({"date": DAY, "workouts": [False]}, "workouts"),
    ({"date": DAY, "metrics": 42}, "metrics"),
    ({"date": DAY, "sleep": []}, "sleep"),
]


def webhook(payload):
    return WebhookRequest("ingest", "POST", {}, {}, json.dumps(payload).encode(), None)


@asynccontextmanager
async def installed(root):
    host = await new_host(root)
    try:
        yield host, await enable(host, HEALTH)
    finally:
        await host.close()


async def summary(plugin):
    return await plugin.invoke_tool("hc_get_summary", {"start_date": DAY, "end_date": NEXT_DAY})


@pytest.mark.parametrize(("payload", "field"), MALFORMED)
def test_adapters_reject_malformed_nested_fields(monkeypatch, payload, field):
    monkeypatch.syspath_prepend(str(REPO / "plugins"))
    adapters = importlib.import_module(f"{HEALTH}.adapters")
    with pytest.raises(adapters.InputError, match=field):
        adapters.parse_payload(payload)


def test_adapters_numeric_energy_and_local_naive_timestamps(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "plugins"))
    adapters = importlib.import_module(f"{HEALTH}.adapters")
    bundle = adapters.parse_payload(MIXED)
    assert bundle.interval_records[1]["value"] == 100
    assert next(iter(bundle.sleep.values()))["total_sleep_hours"] == 7
    assert bundle.workouts[0]["duration_min"] == 60
    simple = adapters.parse_payload(
        {"date": DAY, "sleep": {"start_at": f"{DAY}T00:00:00", "end_at": "2026-12-17T23:00:00Z"}}
    )
    assert next(iter(simple.sleep.values()))["total_sleep_hours"] == 7


def test_missing_tzdata_uses_utc_and_fixed_offsets_for_ingest_and_analytics(root, monkeypatch):
    async def scenario():
        async with installed(root) as (_, plugin):
            adapters = importlib.import_module(plugin.__module__.rpartition(".")[0] + ".adapters")
            missing = Mock(side_effect=ZoneInfoNotFoundError("no tzdata"))
            monkeypatch.setattr(adapters, "ZoneInfo", missing)
            for zone, hours in (
                ("UTC", 0), ("Z", 0), ("+08:00", 8), ("-05:00", -5), ("UTC+8", 8), ("GMT+08:00", 8),
            ):
                assert adapters.timezone_of(zone).utcoffset(None) == timedelta(hours=hours)
            missing.assert_not_called()
            assert adapters.timezone_of("Asia/Shanghai") is UTC
            payload = {"records": [{**STEPS, "endTime": f"{DAY}T20:00:00Z"}]}
            bundle = adapters.parse_payload(payload, tz_name="UTC+8")
            assert bundle.interval_records[0]["day"] == NEXT_DAY
            assert (await plugin.handle_webhook(webhook(payload)))["ok"]
            row, = (await summary(plugin))["daily_metrics"]
            assert row["day"] == DAY and row["steps"] == 100
            assert (await plugin.invoke_tool("hc_recovery_analysis", {}))["ok"]

    asyncio.run(scenario())


def test_webhook_host_authentication_persistence_and_input_errors(root, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", STRONG)

    async def scenario():
        async with installed(root) as (host, plugin):
            assert set(host.get(HEALTH).missing()) == {"webdav_url", "webdav_username", "webdav_password"}
            state = await host.configure(HEALTH, {"sync_mode": "webhook"}, [])
            assert state["missing"] == ["ingest_token"]
            state = await host.configure(HEALTH, {"ingest_token": TOKEN}, [])
            assert state["status"] == "active" and state["has_docs"]
            previous = manager.host()
            manager.set_host(host)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=web.app), base_url="http://localhost"
                ) as client:
                    for headers in ({}, {"Authorization": "Bearer wrong"}):
                        response = await client.post(INGEST, headers=headers, json=MIXED)
                        assert response.status_code == 401
                    client.headers["Authorization"] = f"Bearer {TOKEN}"
                    oversized = await client.post(INGEST, content=b"x" * (2 * 1024 * 1024 + 1))
                    assert oversized.status_code == 413
                    for body in [b"", b"{bad", b"\xff", *(json.dumps(data).encode() for data, _ in MALFORMED)]:
                        response = await client.post(INGEST, content=body)
                        assert response.status_code == 200, response.text
                        result = response.json()
                        assert result["ok"] is False and result["status"] == "invalid_input"
                        assert result["error"]
                    assert host.get(HEALTH).failures == 0
                    assert plugin.store.stats()["ingest_runs"] == 0

                    for duplicate in (0, 1):
                        response = await client.post(INGEST, json=MIXED)
                        assert response.status_code == 200, response.text
                        assert response.json()["ok"] is True and response.json()["duplicate"] == duplicate
                    with closing(sqlite3.connect(plugin.store.path)) as db:
                        assert db.execute("SELECT COUNT(*) FROM ingest_log").fetchone() == (1,)
                        assert db.execute("SELECT steps FROM daily_metrics WHERE day=?", (DAY,)).fetchone() == (100,)
                    data = await summary(plugin)
                    assert data["daily_metrics"][0]["steps"] == data["daily_metrics"][0]["active_energy_kcal"] == 100
                    assert data["sleep_sessions"][0]["total_sleep_hours"] == 7
                    assert data["workout_count"] == 1
            finally:
                manager.set_host(previous)

    asyncio.run(scenario())


async def ingest_records(plugin, *records):
    result = await plugin.handle_webhook(webhook({"records": records}))
    assert result["ok"], result


def test_snapshot_restoration_deduplicates_only_latest_payload_per_source(root):
    async def scenario():
        async with installed(root) as (_, plugin):
            for steps, duplicate in ((100, 0), (200, 0), (100, 0), (100, 1)):
                result = await plugin.handle_webhook(webhook({"date": DAY, "steps": steps}))
                assert result["ok"] and result["duplicate"] == duplicate
                assert (await summary(plugin))["daily_metrics"][0]["steps"] == steps
            assert plugin.store.stats()["ingest_runs"] == 3
            raw = webhook({"date": DAY, "steps": 100}).body_bytes
            assert not plugin.store.ingest_json(raw, source="webdav", tz_name="UTC")["duplicate"]

    asyncio.run(scenario())


def test_snapshot_log_upgrade_preserves_history_and_latest_hash(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "plugins"))
    store = importlib.import_module(f"{HEALTH}.db").HealthStore(tmp_path / "history.sqlite3")
    snapshots = [webhook({"date": DAY, "steps": steps}).body_bytes for steps in (100, 200)]
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("""CREATE TABLE ingest_log (
            payload_sha256 TEXT PRIMARY KEY, source TEXT, imported_days INTEGER,
            imported_sleep INTEGER, imported_workouts INTEGER, created_at TEXT
        )""")
        for raw in snapshots:
            db.execute(
                "INSERT INTO ingest_log VALUES (?, 'webhook', 1, 0, 0, ?)",
                (hashlib.sha256(raw).hexdigest(), DAY),
            )
    store.initialize()
    store.initialize()
    assert store.ingest_json(snapshots[1], source="webhook", tz_name="UTC")["duplicate"]
    assert not store.ingest_json(snapshots[0], source="webhook", tz_name="UTC")["duplicate"]
    assert store.stats()["ingest_runs"] == 3


def test_mixed_revisions_accept_untimed_corrections_but_retain_the_latest_revision(root):
    async def scenario():
        async with installed(root) as (_, plugin):
            def records(value, revision=None):
                fields = {"id": "same"}
                if revision:
                    fields["updatedAt"] = f"{DAY}T{revision}:00:00Z"
                return (
                    {**STEPS, **fields, "count": value * 100},
                    {**NIGHT, **fields, "endTime": f"{DAY}T0{value}:00:00"},
                    {"recordType": "ExerciseSessionRecord", **fields, **WINDOW,
                     "endTime": f"{DAY}T08:{value}0:00", "exerciseType": "running"},
                )

            await ingest_records(plugin, *records(3, "12"))
            await ingest_records(plugin, *records(2))
            for record, expected in ((records(1, "11"), 2), (records(4, "12"), 4)):
                await ingest_records(plugin, *record)
                data = await summary(plugin)
                assert data["daily_metrics"][0]["steps"] == expected * 100
                assert data["sleep_sessions"][0]["total_sleep_hours"] == expected
                workouts = await plugin.invoke_tool("hc_list_workouts", {"start_date": DAY, "end_date": DAY})
                assert [row["duration_min"] for row in workouts["workouts"]] == [expected * 10]

    asyncio.run(scenario())


def test_point_samples_are_ordered_per_day_and_metric_across_batches(root):
    async def scenario():
        async with installed(root) as (_, plugin):
            late = {
                "recordType": "RestingHeartRateRecord", "time": f"{DAY}T12:00:00Z",
                "beatsPerMinute": 58, "updatedAt": f"{DAY}T12:10:00Z",
            }
            early = {**late, "time": f"{DAY}T08:00:00+08:00", "beatsPerMinute": 70}
            await ingest_records(plugin, late, early)
            assert (await summary(plugin))["averages"]["resting_heart_rate"] == 58
            plugin.store.initialize()
            await ingest_records(
                plugin,
                {**early, "updatedAt": f"{NEXT_DAY}T10:00:00Z"},
                {"recordType": "OxygenSaturationRecord", "time": early["time"], "percentage": 97},
                {"recordType": "WeightRecord", "time": late["time"], "weight": {"inKilograms": 66}},
            )
            await ingest_records(
                plugin, {**late, "time": f"{DAY}T20:00:00+08:00", "beatsPerMinute": 65,
                         "updatedAt": f"{DAY}T12:05:00Z"},
            )
            for hour, value in (("20", 65), ("08", 70)):
                result = await plugin.handle_webhook(webhook({
                    "date": DAY, "timestamp": f"{DAY}T{hour}:00:00+08:00",
                    "metrics": {"avg_hr": value, "hrv_ms": value},
                }))
                assert result["ok"]
            await ingest_records(plugin, {"recordType": "WeightRecord", "time": early["time"], "weightKg": 69})
            row, = (await summary(plugin))["daily_metrics"]
            assert row["resting_heart_rate"] == 58 and row["spo2_pct"] == 97
            assert row["avg_heart_rate"] == row["hrv_ms"] == 65 and row["weight_kg"] == 66
            await ingest_records(plugin, {**late, "beatsPerMinute": 59, "updatedAt": f"{DAY}T12:15:00Z"})
            assert (await summary(plugin))["averages"]["resting_heart_rate"] == 59

    asyncio.run(scenario())


def test_interval_corrections_use_origin_and_canonical_times_not_values(root):
    async def scenario():
        async with installed(root) as (_, plugin):
            await ingest_records(plugin, STEPS, ENERGY)
            utc = {"startTime": f"{DAY}T00:00:00Z", "endTime": f"{DAY}T01:00:00Z"}
            await ingest_records(
                plugin,
                {**STEPS, **utc, "count": 120},
                {**ENERGY, **utc, "energy": {"inKilocalories": 120}},
            )
            row, = (await summary(plugin))["daily_metrics"]
            assert row["steps"] == row["active_energy_kcal"] == 120

            watch = {"metadata": {"dataOrigin": {"packageName": "watch"}}}
            await ingest_records(plugin, {**STEPS, **watch, "count": 5})
            await ingest_records(plugin, {**STEPS, **watch, "count": 6})
            row, = (await summary(plugin))["daily_metrics"]
            assert row["steps"] == 126

    asyncio.run(scenario())


def test_record_id_corrections_move_days_and_ignore_stale_revisions(root):
    async def scenario():
        async with installed(root) as (_, plugin):
            first = {"metadata": {"id": "shared-id", "lastModifiedTime": f"{DAY}T09:00:00Z"}}
            await ingest_records(
                plugin, {**STEPS, **first}, {**ENERGY, **first},
                {"recordType": "RestingHeartRateRecord", "time": f"{DAY}T12:00:00", "beatsPerMinute": 60},
            )
            moved = {
                "startTime": f"{NEXT_DAY}T08:00:00", "endTime": f"{NEXT_DAY}T09:00:00",
                "updatedAt": f"{NEXT_DAY}T11:00:00+08:00",
            }
            await ingest_records(
                plugin,
                {**STEPS, **moved, "id": "shared-id", "count": 120},
                {**ENERGY, **moved, "recordId": "shared-id", "energy": 80},
            )
            stale = {"metadata": {"id": "shared-id", "lastModifiedTime": f"{NEXT_DAY}T02:30:00Z"}}
            await ingest_records(
                plugin, {**STEPS, **stale, "count": 110}, {**ENERGY, **stale, "energy": 90}
            )
            old, current = (await summary(plugin))["daily_metrics"]
            assert old["resting_heart_rate"] == 60
            assert old["steps"] is None and old["active_energy_kcal"] is None
            assert current["day"] == NEXT_DAY and current["steps"] == 120
            assert current["active_energy_kcal"] == 80

    asyncio.run(scenario())


def test_persisted_sleep_segments_revisions_and_primary_window(root):
    async def scenario():
        async with installed(root) as (_, plugin):
            main = {**NIGHT, "metadata": {"id": "main", "lastModifiedTime": f"{DAY}T08:00:00Z"}}
            nap = {
                "recordType": "SleepSessionRecord",
                "startTime": f"{DAY}T13:00:00", "endTime": f"{DAY}T14:30:00+08:00",
                "stages": [
                    {"startTime": f"{DAY}T13:00:00", "endTime": f"{DAY}T06:00:00Z", "stage": "deep"},
                    {"startTime": f"{DAY}T06:00:00Z", "endTime": f"{DAY}T14:30:00", "stage": 1},
                ],
            }
            await ingest_records(plugin, main)
            assert (await summary(plugin))["sleep_sessions"][0]["total_sleep_hours"] == 7
            plugin.store.initialize()
            await ingest_records(plugin, nap)
            night, = (await summary(plugin))["sleep_sessions"]
            assert night["total_sleep_hours"] == 8
            assert night["bedtime_at"] == f"{DAY}T00:00:00+08:00"
            assert night["wakeup_at"] == NIGHT["endTime"]

            revision = {
                **NIGHT, "endTime": f"{DAY}T07:30:00+08:00",
                "metadata": {"id": "main", "lastModifiedTime": f"{DAY}T09:00:00Z"},
            }
            await ingest_records(plugin, revision)
            await ingest_records(plugin, {**main, "endTime": f"{DAY}T06:00:00"}, nap)
            night, = (await summary(plugin))["sleep_sessions"]
            assert night["total_sleep_hours"] == 8.5 and night["wakeup_at"] == revision["endTime"]
            assert night["deep_hours"] == 1 and night["awake_hours"] == 0.5
            assert night["efficiency_pct"] == 94.4
            with closing(plugin.store.connect()) as db:
                assert db.execute("SELECT COUNT(*) FROM sleep_segments").fetchone()[0] == 2

            moved = {
                "recordType": "SleepSessionRecord", "id": "main", "updatedAt": f"{NEXT_DAY}T10:00:00Z",
                "startTime": f"{NEXT_DAY}T00:00:00", "endTime": f"{NEXT_DAY}T07:30:00",
            }
            await ingest_records(plugin, moved, revision)
            old, current = (await summary(plugin))["sleep_sessions"]
            assert old["total_sleep_hours"] == 1 and current["total_sleep_hours"] == 7.5

    asyncio.run(scenario())


def test_daily_snapshots_and_corrected_workouts_replace_existing_rows(root):
    async def scenario():
        async with installed(root) as (_, plugin):
            for hours, minutes in ((7, 45), (6, 30)):
                result = await plugin.handle_webhook(webhook({
                    "date": DAY, "sleep": {"total_hours": hours},
                    "workouts": [
                        {"type": "running", "start_at": f"{DAY}T08:00:00", "duration_min": minutes}
                    ],
                }))
                assert result["ok"], result
            assert (await summary(plugin))["sleep_sessions"][0]["total_sleep_hours"] == 6
            workout = {"recordType": "ExerciseSessionRecord", "exerciseType": "walking", **WINDOW}
            await ingest_records(plugin, {**workout, "metadata": {"id": "walk"}})
            await ingest_records(
                plugin,
                {**workout, "id": "walk", "startTime": f"{DAY}T08:40:00"},
            )
            result = await plugin.invoke_tool("hc_list_workouts", {"start_date": DAY, "end_date": DAY})
            assert [(w["workout_type"], w["duration_min"]) for w in result["workouts"]] == [
                ("walking", 20), ("running", 30)
            ]

    asyncio.run(scenario())


def test_host_rejects_impossible_calendar_dates_without_plugin_failures(root):
    async def scenario():
        async with installed(root) as (host, _):
            await host.configure(HEALTH, {"sync_mode": "webhook", "ingest_token": TOKEN}, [])
            error = "日期无效，请使用有效的 YYYY-MM-DD 日期"
            for name, field in (("hc_get_summary", "end_date"), ("hc_list_workouts", "start_date")):
                tool = f"plugin__{HEALTH}__{name}"
                result = await host.invoke(tool, {field: "2026-02-31"}, host.binding(tool))
                assert result["ok"] is False and result["error"] == error
                assert host.get(HEALTH).failures == 0

            view = await host.render_view(HEALTH, "daily_dashboard", {"date": "2026-02-31"})
            assert view["status"] == "error" and view["spec"]["blocks"] == []
            assert view["spec"]["empty_message"] == view["fallback_markdown"] == error
            assert host.get(HEALTH).failures == 0

    asyncio.run(scenario())


def test_android_health_webhook_xiaomi_import_analytics_and_view(root, tmp_path):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, HEALTH, "local")
            dashboard = next(v for v in host.get(HEALTH).manifest["views"] if v["id"] == "daily_dashboard")
            empty = await plugin.render_view("daily_dashboard", {}, ViewRenderContext())
            assert empty.status == "empty" and empty.title == dashboard["title"]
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
            req = webhook({"days": days_payload})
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
                f'1001,wearable,day_steps,{day_ts},"{{""steps"": 11200, ""calories"": 510}}",{day_ts}\n'
                f'1001,wearable,resting_heart_rate,{day_ts},"{{""bpm"": 56}}",{day_ts}\n'
                f'1001,wearable,spo2,{day_ts},"{{""spo2"": 98}}",{day_ts}\n'
                f'1001,wearable,sleep,{wake_ts},"{{""sleep_deep_duration"": 110, ""sleep_light_duration"": 230, ""sleep_rem_duration"": 100, ""sleep_awake_duration"": 10, ""duration"": 440, ""bedtime"": {bed_ts}, ""wake_up_time"": {wake_ts}}}",{wake_ts}\n'
            )
            sport_csv = (
                "Uid,Sid,Key,Time,Value,UpdateTime\n"
                f'1001,wearable,outdoor_running,{day_ts},"{{""duration"": 2400, ""distance"": 6400, ""calories"": 420, ""avg_hrm"": 152}}",{day_ts}\n'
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
            assert view.title == dashboard["title"]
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


@pytest.mark.parametrize("suffix", [".csv", ".zip"])
def test_xiaomi_segment_identity_and_same_size_mtime_restoration(root, tmp_path, suffix):
    path = tmp_path / f"watch{suffix}"
    ts = int(datetime.fromisoformat(f"{DAY}T10:00:00+08:00").timestamp())

    async def scenario():
        async with installed(root) as (_, plugin):
            sizes = set()
            for steps, duplicate in ((100, 0), (200, 0), (100, 0), (100, 1)):
                row = f'steps,{ts},"{{""steps"": {steps}}}"\n'
                content = "Key,Time,Value\n" + row * 2
                if suffix == ".csv":
                    path.write_bytes(content.encode())
                else:
                    with zipfile.ZipFile(path, "w") as zf:
                        zf.writestr(zipfile.ZipInfo("hlth_center_fitness_data.csv"), content)
                os.utime(path, (ts, ts))
                sizes.add((path.stat().st_size, path.stat().st_mtime_ns))
                result = await plugin.import_xiaomi_archive(str(path))
                assert result.ok and result.data["duplicate"] == duplicate
                assert (await summary(plugin))["daily_metrics"][0]["steps"] == steps
            assert len(sizes) == 1 and plugin.store.stats()["ingest_runs"] == 3
            with closing(plugin.store.connect()) as db:
                digest = db.execute("SELECT payload_sha256 FROM ingest_log ORDER BY rowid DESC LIMIT 1").fetchone()[0]
            assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
            other = tmp_path / f"second{suffix}"
            other.write_bytes(path.read_bytes())
            assert (await plugin.import_xiaomi_archive(str(other))).data["duplicate"] == 0
            assert (await plugin.import_xiaomi_archive(str(path))).data["duplicate"] == 1

    asyncio.run(scenario())


def test_host_reports_corrupt_xiaomi_zip_without_plugin_failures(root, tmp_path):
    path = tmp_path / "watch.zip"
    member = "hlth_center_fitness_data.csv"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, "Key,Time,Value\n")
    bad_crc = path.read_bytes().replace(b"Key,Time,Value", b"Key,Time,Other")
    encrypted = bytearray(path.read_bytes())
    # Set the encryption bit in both the local header and the central directory.
    encrypted[6] |= 1
    encrypted[encrypted.index(b"PK\x01\x02") + 8] |= 1
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, "Key,Time,Value\n")
    bad_deflate = bytearray(path.read_bytes())
    # Reserved DEFLATE block type immediately after the local header and filename.
    bad_deflate[30 + len(member)] = 0x07
    invalid_zip = "无效或已损坏的小米运动健康 ZIP 压缩包"

    async def scenario():
        async with installed(root) as (host, plugin):
            await host.configure(HEALTH, {"xiaomi_import_path": str(path)}, [])
            for content, error in (
                (b"not a zip", invalid_zip),
                (bad_crc, invalid_zip),
                (bad_deflate, invalid_zip),
                (encrypted, "暂不支持加密的小米运动健康 ZIP 压缩包，请先解压后再导入 CSV"),
            ):
                path.write_bytes(content)
                result = await host.action(HEALTH, "import_xiaomi_archive")
                assert result["ok"] is False and result["error"] == error
                assert host.get(HEALTH).failures == 0
                assert plugin.store.stats()["ingest_runs"] == 0

    asyncio.run(scenario())


def test_host_reports_oversized_xiaomi_csv_field_without_plugin_failures(root, tmp_path):
    path = tmp_path / "watch.csv"
    path.write_bytes(b"Key,Time,Value\nsteps,1797609600," + b"x" * (csv.field_size_limit() + 1))

    async def scenario():
        async with installed(root) as (host, plugin):
            await host.configure(HEALTH, {"xiaomi_import_path": str(path)}, [])
            result = await host.action(HEALTH, "import_xiaomi_archive")
            assert result["ok"] is False and result["error"] == "小米运动健康 CSV 文件格式异常，无法解析"
            assert host.get(HEALTH).failures == 0
            assert plugin.store.stats()["ingest_runs"] == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(("filename", "key", "field"), [
    ("hlth_center_fitness_data.csv", "sleep", "sleep_deep_duration"),
    ("hlth_center_sport_record.csv", "running", "duration"),
])
def test_xiaomi_invalid_numeric_fields_report_the_row_not_the_value(tmp_path, monkeypatch, filename, key, field):
    monkeypatch.syspath_prepend(str(REPO / "plugins"))
    xiaomi = importlib.import_module(f"{HEALTH}.xiaomi_import")
    path = tmp_path / filename
    path.write_text(f'Key,Time,Value\n{key},1797609600,"{{""{field}"": ""abc""}}"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="CSV 第 1 条记录的数值无效") as error:
        xiaomi.import_xiaomi_archive(path)
    assert "abc" not in str(error.value)


def test_oversized_xiaomi_csv_and_late_zip_member_fail_without_partial_import(root, tmp_path, monkeypatch):
    ts = int(datetime.fromisoformat(f"{DAY}T10:00:00+08:00").timestamp())
    one_row = f'Key,Time,Value\nsteps,{ts},"{{""steps"": 100}}"\n'

    async def scenario():
        async with installed(root) as (_, plugin):
            path = tmp_path / "watch.csv"
            path.write_bytes(one_row.encode() + b"ignored,0,{}\n" * 500_000)
            result = await plugin.import_xiaomi_archive(str(path))
            assert not result.ok and "500,000" in result.error
            assert not plugin.store.stats()["ingest_runs"] and not plugin.store.stats()["days"]

            xiaomi = importlib.import_module(plugin.__module__.rpartition(".")[0] + ".xiaomi_import")
            monkeypatch.setattr(xiaomi, "MAX_ROWS", 1)
            archive = tmp_path / "watch.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("hlth_center_fitness_data.csv", one_row)
                zf.writestr("hlth_center_sport_record.csv", one_row + "ignored,0,{}\n")
            result = await plugin.import_xiaomi_archive(str(archive))
            assert not result.ok and "行上限" in result.error
            assert not plugin.store.stats()["ingest_runs"] and not plugin.store.stats()["days"]
            path.write_bytes(one_row.encode())
            assert (await plugin.import_xiaomi_archive(str(path))).ok
            assert plugin.store.stats()["ingest_runs"] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("port", ["", "abc", "0", "65536"])
def test_webdav_invalid_ports_report_friendly_errors(monkeypatch, port):
    monkeypatch.syspath_prepend(str(REPO / "plugins"))
    sync = importlib.import_module(f"{HEALTH}.sync")
    with pytest.raises(ValueError, match="^WebDAV 目录地址端口无效$"):
        sync.validate_webdav_url(f"https://dav.example.com:{port}/dav/")


def test_webdav_downloads_only_decoded_same_origin_descendants(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "plugins"))
    sync = importlib.import_module(f"{HEALTH}.sync")
    store = sync.HealthStore(tmp_path / "dav.sqlite3")
    store.initialize()
    base_url = "https://dav.example/dav/"
    hrefs = [
        "/dav/%2e%2e/private.json", "/dav/..%2fsecret.json", "/dav/%252e%252e/secret.json",
        "/dav/sub/../inside.json", "/dav/./local.json", "/dav/%5Cother.json", "/dav/x%00.json",
        "/dav-other/file.json", "/dav/%2Fdeep.json", "https://other.example/dav/cross.json",
        "//other.example/dav/host.json", "http://dav.example/dav/plain.json",
        "https://dav.example:8443/dav/port.json", "today%20one.json", "/dav/valid.json",
    ]
    body = "".join(f"<response><href>{href}</href></response>" for href in hrefs)
    http = Mock(
        request=AsyncMock(return_value=Mock(content=f"<multistatus>{body}</multistatus>".encode())),
        get=AsyncMock(return_value=Mock(content=webhook({"date": DAY, "steps": 1}).body_bytes)),
    )

    async def scenario():
        result = await sync.pull_webdav(http, store, base_url=base_url, username="demo", password="test-only")
        assert result["discovered"] == 2
        assert [call.args[0] for call in http.get.await_args_list] == [
            base_url + "today%20one.json", base_url + "valid.json"
        ]
        with pytest.raises(ValueError):
            await sync.pull_webdav(http, store, base_url=base_url + "%2e%2e/", username="demo", password="test-only")
        http.request.assert_awaited_once()

    asyncio.run(scenario())


def test_webdav_xml_rejects_dtd_and_size_before_parsing(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "plugins"))
    sync = importlib.import_module(f"{HEALTH}.sync")
    parser = Mock(side_effect=AssertionError("unsafe XML reached the parser"))
    monkeypatch.setattr(sync.ET, "fromstring", parser)
    internal = (
        b'<!DOCTYPE multistatus [<!ENTITY label "test"><!ENTITY pair "&label;&label;">]>'
        b"<multistatus>&pair;</multistatus>"
    ).ljust(278)
    for payload in (internal, b"<!dOcTyPe x><x/>", b'<!EnTiTy x "test"><x/>'):
        with pytest.raises(ValueError, match="DOCTYPE|ENTITY"):
            sync._extract_json_entries(payload, "https://dav.example/dav/")
    with pytest.raises(ValueError, match="1 MiB"):
        sync._extract_json_entries(b" " * (1024 * 1024 + 1), "https://dav.example/dav/")
    parser.assert_not_called()


def test_android_health_webdav_pull_with_health_connect_json(root, monkeypatch):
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


def listing(*entries):
    responses = "".join(
        f"<D:response><D:href>/dav/NekoHealth/{name}.json</D:href>"
        f"<D:propstat><D:prop><D:getetag>{etag}</D:getetag>"
        f"<D:getlastmodified>{modified}</D:getlastmodified></D:prop></D:propstat></D:response>"
        for name, etag, modified in entries
    )
    return httpx.Response(207, text=f'<D:multistatus xmlns:D="DAV:">{responses}</D:multistatus>')


@asynccontextmanager
async def webdav(root, monkeypatch, handler):
    async with installed(root) as (host, plugin):
        mock_outbound(monkeypatch, plugin.ctx.http, handler, dns={"dav.jianguoyun.com": ["1.1.1.1"]})
        state = await host.configure(
            HEALTH,
            {
                "sync_mode": "webdav", "pull_interval_minutes": 0,
                "webdav_url": "https://dav.jianguoyun.com/dav/NekoHealth/",
                "webdav_username": "user@example.com", "webdav_password": "test-app-password",
            },
            [],
        )
        assert state["status"] == "active"
        yield host, plugin


def test_webdav_seen_upgrade_preserves_validators_and_retry_state(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "plugins"))
    store = importlib.import_module(f"{HEALTH}.db").HealthStore(tmp_path / "legacy.sqlite3")
    with closing(sqlite3.connect(store.path)) as db:
        db.executescript("""
            CREATE TABLE webdav_seen (
                url TEXT PRIMARY KEY, etag TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
            );
            INSERT INTO webdav_seen VALUES ('old.json', 'v1', '2026-12-18');
        """)
    store.initialize()
    store.mark_webdav_seen("bad.json", "v2", "", fail_count=1)
    store.initialize()
    seen = store.get_webdav_seen()
    assert seen["old.json"]["etag"] == "v1" and seen["old.json"]["status"] == "ok"
    assert seen["bad.json"]["status"] == "failed" and seen["bad.json"]["fail_count"] == 1
    assert store.webdav_failure_stats() == {"failed": 1, "retry_pending": 1}


def test_webdav_rejected_first_page_does_not_starve_new_files_or_changed_versions(root, monkeypatch):
    gets = []
    versions = [(f"{i:02}", "v1", "Mon, 14 Dec 2026 00:00:00 GMT") for i in range(41)]

    def handler(request):
        if request.method == "PROPFIND":
            return listing(*versions)
        i = int(request.url.path.rsplit("/", 1)[-1].removesuffix(".json"))
        gets.append(i)
        if i == 40 or versions[i][1:] != versions[40][1:]:
            return httpx.Response(200, json={"date": DAY, "steps": 100 + i})
        return httpx.Response(200, content=b"{invalid")

    async def scenario():
        async with webdav(root, monkeypatch, handler) as (host, plugin):
            first = await host.action(HEALTH, "sync_now")
            assert first["ok"] is False and "JSON" in first["error"]
            assert first["data"]["rejected"] == 40 and first["data"]["remaining"] == 1
            assert first["data"]["retry_pending"] == 40 and first["data"]["imported_files"] == 0
            for row in plugin.store.get_webdav_seen().values():
                assert row["status"] == "failed" and row["fail_count"] == 1
                assert row["next_retry_at"] == row["last_checked_at"] + 60
            retry = next(item for item in plugin.get_status_panel()["checklist"] if item["id"] == "webdav_retry")
            assert retry["status"] == "warn" and "上次拒绝 40" in retry["detail"]
            assert "等待重试 40" in retry["detail"] and first["error"] in retry["detail"]

            second = await host.action(HEALTH, "sync_now")
            assert second["ok"] and second["data"]["imported_files"] == 1
            assert second["data"]["rejected"] == second["data"]["remaining"] == 0
            assert gets == list(range(41))
            assert (await summary(plugin))["averages"]["steps"] == 140

            versions[0] = ("00", "v1", "Tue, 15 Dec 2026 00:00:00 GMT")
            versions[1] = ("01", "v2", versions[1][2])
            third = await plugin.sync_now()
            assert third.ok and third.data["imported_files"] == 2
            assert third.data["retry_pending"] == 38 and gets[41:] == [0, 1]

            with closing(plugin.store.connect()) as db, db:
                db.execute("UPDATE webdav_seen SET next_retry_at=0 WHERE url LIKE '%/02.json'")
            retry = await plugin.sync_now()
            assert not retry.ok and retry.data["rejected"] == 1 and gets[-1] == 2
            failed = next(row for url, row in plugin.store.get_webdav_seen().items() if url.endswith("/02.json"))
            assert failed["fail_count"] == 2 and failed["next_retry_at"] == failed["last_checked_at"] + 120

    asyncio.run(scenario())


def test_webdav_due_retry_precedes_forty_validator_free_rechecks(root, monkeypatch):
    entries = [(f"file{i:02}", "", "") for i in range(40)]
    gets = []

    def handler(request):
        if request.method == "PROPFIND":
            return listing(*entries)
        name = request.url.path.rsplit("/", 1)[-1]
        gets.append(name)
        return httpx.Response(200, json={"date": DAY, "steps": 200 if name == "retry.json" else 100})

    async def scenario():
        async with webdav(root, monkeypatch, handler) as (_, plugin):
            assert (await plugin.sync_now()).ok
            entries.append(("retry", "v1", ""))
            plugin.store.mark_webdav_seen(
                "https://dav.jianguoyun.com/dav/NekoHealth/retry.json", "v1", fail_count=1
            )
            with closing(plugin.store.connect()) as db, db:
                db.execute("UPDATE webdav_seen SET next_retry_at=0, last_checked_at=0")
            gets.clear()
            result = await plugin.sync_now()
            assert len(gets) == 40 and gets[0] == "retry.json"
            assert result.ok and result.data["failed"] == 0 and result.data["remaining"] == 1
            assert result.data["duplicates"] == 39
            assert (await summary(plugin))["averages"]["steps"] == 200

    asyncio.run(scenario())


def test_webdav_without_validators_rechecks_by_content_hash(root, monkeypatch):
    payload = {"date": DAY, "steps": 100}
    gets = []

    def handler(request):
        if request.method == "PROPFIND":
            return listing(("today", "", ""))
        gets.append(payload["steps"])
        return httpx.Response(200, json=payload)

    async def scenario():
        async with webdav(root, monkeypatch, handler) as (_, plugin):
            assert (await plugin.sync_now()).data["imported_files"] == 1
            payload["steps"] = 120
            assert (await plugin.sync_now()).data["imported_files"] == 0 and gets == [100]
            sync = importlib.import_module(plugin.__module__.rpartition(".")[0] + ".sync")
            monkeypatch.setattr(sync, "NO_VALIDATOR_RECHECK_SEC", 0)
            assert (await plugin.sync_now()).data["imported_files"] == 1
            assert (await summary(plugin))["averages"]["steps"] == 120
            assert (await plugin.sync_now()).data["duplicates"] == 1
            assert gets == [100, 120, 120] and plugin.store.stats()["ingest_runs"] == 2

    asyncio.run(scenario())


def test_webdav_poll_and_manual_sync_share_a_lock_and_surface_errors(root, monkeypatch):
    async def scenario():
        fetching = asyncio.Event()
        resume = asyncio.Event()
        requests = []
        fail_listing = False

        async def handler(request):
            requests.append(request.method)
            if request.method == "PROPFIND":
                return httpx.Response(503) if fail_listing else listing(("today", "v1", ""))
            fetching.set()
            await resume.wait()
            return httpx.Response(200, json={"date": DAY, "steps": 100})

        async with webdav(root, monkeypatch, handler) as (_, plugin):
            module = importlib.import_module(plugin.__module__)
            loop = Mock(wraps=asyncio)
            loop.sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
            monkeypatch.setattr(module, "asyncio", loop)
            poll = asyncio.create_task(plugin._poll_loop(1))
            await asyncio.wait_for(fetching.wait(), timeout=2)
            manual = asyncio.create_task(plugin.sync_now())
            await asyncio.sleep(0)
            assert requests == ["PROPFIND", "GET"] and not manual.done()
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await poll
            assert (await manual).ok
            assert requests.count("GET") == 1

            fail_listing = True
            loop.sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
            notify = Mock()
            monkeypatch.setattr(plugin.ctx, "notify_state_changed", notify)
            with pytest.raises(asyncio.CancelledError):
                await plugin._poll_loop(1)
            notify.assert_called_once()
            panel = plugin.get_status_panel()
            assert any("无法读取 WebDAV 目录" in item["detail"] for item in panel["checklist"])

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["before_ingest", "in_transaction"])
def test_cancelled_webdav_worker_unwinds_before_next_sync_without_committing(root, monkeypatch, phase):
    requests = []

    def handler(request):
        requests.append(request.method)
        version = requests.count("PROPFIND")
        if request.method == "PROPFIND":
            return listing(("today", f"v{version}", ""))
        return httpx.Response(200, json={"date": DAY, "steps": version * 100, "sleep": {"total_hours": 7}})

    async def scenario():
        async with webdav(root, monkeypatch, handler) as (_, plugin):
            started = asyncio.Event()
            release = threading.Event()
            loop = asyncio.get_running_loop()
            if phase == "before_ingest":
                target, method = plugin.store, "ingest_json"
            else:
                target, method = importlib.import_module(plugin.store.__module__), "_rebuild_sleep"
            original = getattr(target, method)

            def pause_first(*args, **kwargs):
                if not release.is_set():
                    loop.call_soon_threadsafe(started.set)
                    assert release.wait(timeout=5)
                return original(*args, **kwargs)

            monkeypatch.setattr(target, method, pause_first)
            first = asyncio.create_task(plugin.sync_now())
            try:
                await asyncio.wait_for(started.wait(), timeout=3)
                first.cancel()
                second = asyncio.create_task(plugin.sync_now())
                await asyncio.sleep(0)
                first.cancel()
                await asyncio.sleep(0)
                assert not first.done() and not second.done()
                assert requests == ["PROPFIND", "GET"]
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(first, timeout=3)
            assert (await asyncio.wait_for(second, timeout=3)).ok
            assert requests == ["PROPFIND", "GET", "PROPFIND", "GET"]
            assert (await summary(plugin))["averages"]["steps"] == 200
            assert plugin.store.stats()["ingest_runs"] == 1
            seen, = plugin.store.get_webdav_seen().values()
            assert seen["etag"] == "v2"

    asyncio.run(scenario())


def test_superseded_generation_cannot_write_after_a_newer_webdav_commit(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "plugins"))
    store = importlib.import_module(f"{HEALTH}.db").HealthStore(tmp_path / "sync.sqlite3")
    store.initialize()
    older = store.begin_sync()
    newer = store.begin_sync()

    def write(run, steps):
        raw = webhook({"date": DAY, "steps": steps}).body_bytes
        store.ingest_json(raw, source="webdav", tz_name="UTC", sync_run=run)

    write(newer, 200)
    with pytest.raises(asyncio.CancelledError):
        write(older, 100)
    with closing(store.connect()) as db:
        assert db.execute("SELECT steps FROM daily_metrics").fetchone()[0] == 200


def test_webdav_batch_deadline_keeps_unfinished_files_pending(root, monkeypatch):
    gets = []

    async def handler(request):
        if request.method == "PROPFIND":
            return listing(("a", "v1", ""), ("b", "v1", ""))
        gets.append(request.url.path)
        await asyncio.sleep(3)
        return httpx.Response(200, json={"date": DAY, "steps": 1})

    async def scenario():
        async with webdav(root, monkeypatch, handler) as (_, plugin):
            module = importlib.import_module(plugin.__module__)
            monkeypatch.setattr(module, "BATCH_DEADLINE_SEC", 0.2)
            result = await asyncio.wait_for(plugin.sync_now(), timeout=2)
            assert result.data["remaining"] == 2 and result.data["rejected"] == 0
            assert len(gets) == 1 and not plugin.store.get_webdav_seen()

    asyncio.run(scenario())


def test_webdav_only_file_timeouts_count_as_failures_when_batch_timer_fires_early(root, monkeypatch):
    async def handler(request):
        if request.method == "PROPFIND":
            return listing(("a", "v1", ""), ("b", "v1", ""))
        if request.url.path.endswith("/a.json"):
            raise httpx.ConnectTimeout("timeout")
        await asyncio.Event().wait()

    async def scenario():
        async with webdav(root, monkeypatch, handler) as (_, plugin):
            module = importlib.import_module(plugin.__module__)
            sync = importlib.import_module(plugin.__module__.rpartition(".")[0] + ".sync")
            monkeypatch.setattr(module, "BATCH_DEADLINE_SEC", 0.2)
            # Keep the plugin clock before its deadline while the real event-loop timer expires.
            clock = Mock(wraps=sync.time)
            clock.monotonic.return_value = 0.0
            monkeypatch.setattr(sync, "time", clock)
            result = await asyncio.wait_for(plugin.sync_now(), timeout=2)
            assert result.data["remaining"] == result.data["rejected"] == 1
            assert result.data["failed"] == result.data["retry_pending"] == 1
            failed_url, = plugin.store.get_webdav_seen()
            assert failed_url.endswith("/a.json")

    asyncio.run(scenario())


def test_android_health_review_fixes_schema_intervals_sleep_pagination_views_and_xiaomi(
    root, tmp_path, monkeypatch
):
    today = date.today()
    day_str = today.isoformat()

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, HEALTH, "local")

            # 1. Empty store: trends has_data must be False, empty view uses empty_message + blocks=[]
            empty_trends = await plugin.invoke_tool("hc_training_trends", {"weeks": 4})
            assert empty_trends["has_data"] is False
            empty_view = await plugin.render_view("daily_dashboard", {"days": 7}, ViewRenderContext())
            assert empty_view.status == "empty"
            assert empty_view.spec["blocks"] == []
            assert "empty_message" in empty_view.spec

            # 2. Nested metrics dict + sleep start_at/end_at + workout duration_sec
            nested_payload = {
                "date": day_str,
                "metrics": {"steps": 4200, "resting_heart_rate": 61, "spo2_pct": 94.0},
                "sleep": {
                    "start_at": f"{day_str}T01:00:00+08:00",
                    "end_at": f"{day_str}T06:00:00+08:00",
                },
                "workouts": [
                    {
                        "workout_type": "running",
                        "start_at": f"{day_str}T07:00:00+08:00",
                        "duration_sec": 2100,
                        "energy_kcal": 300,
                    }
                ],
            }
            res = await plugin.handle_webhook(webhook(nested_payload))
            assert res["ok"] is True and res["days"] == 1 and res["sleep"] == 1 and res["workouts"] == 1
            workouts = await plugin.invoke_tool("hc_list_workouts", {"limit": 5})
            assert workouts["workouts"][0]["duration_min"] == 35.0

            # 3. Alert view block uses valid alert_list and digest enforces scope/include_facts/alert cap
            alert_view = await plugin.render_view("daily_dashboard", {"days": 7}, ViewRenderContext())
            alert_blocks = [b for b in alert_view.spec["blocks"] if b["type"] == "alert_list"]
            assert alert_blocks and all(b["type"] != "alerts" for b in alert_view.spec["blocks"])
            assert await plugin.collect_digest(
                DigestRequest(scope="unknown", period_key=day_str, start_date=day_str, end_date=day_str)
            ) is None
            no_facts = await plugin.collect_digest(
                DigestRequest(
                    scope="daily",
                    period_key=day_str,
                    start_date=day_str,
                    end_date=day_str,
                    include_facts=False,
                )
            )
            assert no_facts is not None and no_facts.facts == []
            assert len(no_facts.alerts) <= 3
            assert await plugin.collect_digest(
                DigestRequest(
                    scope="dreaming",
                    period_key=day_str,
                    start_date=day_str,
                    end_date=day_str,
                    include_facts=False,
                )
            ) is None

            # 4. Multi-batch Health Connect interval StepsRecord accumulates across batches idempotently,
            #    and SleepSessionRecord without stages + multi-session sums deterministically
            hc_day = (today - timedelta(days=1)).isoformat()
            batch1 = {
                "records": [
                    {
                        "recordType": "StepsRecord",
                        "startTime": f"{hc_day}T08:00:00+08:00",
                        "endTime": f"{hc_day}T12:00:00+08:00",
                        "count": 3000,
                    },
                    {
                        "recordType": "SleepSessionRecord",
                        "startTime": f"{hc_day}T00:00:00+08:00",
                        "endTime": f"{hc_day}T07:00:00+08:00",
                    },
                    {
                        "recordType": "SleepSessionRecord",
                        "startTime": f"{hc_day}T13:30:00+08:00",
                        "endTime": f"{hc_day}T14:00:00+08:00",
                    },
                ]
            }
            batch2 = {
                "records": [
                    {
                        "recordType": "StepsRecord",
                        "startTime": f"{hc_day}T12:00:00+08:00",
                        "endTime": f"{hc_day}T18:00:00+08:00",
                        "count": 5000,
                    },
                    # Repeat batch1's interval to confirm deduplication
                    {
                        "recordType": "StepsRecord",
                        "startTime": f"{hc_day}T08:00:00+08:00",
                        "endTime": f"{hc_day}T12:00:00+08:00",
                        "count": 3000,
                    },
                ]
            }
            await plugin.handle_webhook(webhook(batch1))
            await plugin.handle_webhook(webhook(batch2))
            hc_summ = await plugin.invoke_tool(
                "hc_get_summary", {"start_date": hc_day, "end_date": hc_day}
            )
            assert hc_summ["daily_metrics"][0]["steps"] == 8000
            assert hc_summ["sleep_sessions"][0]["total_sleep_hours"] == 7.5

            # 5. Xiaomi CSV row order (day_steps followed by interval steps) must never double-count
            x_day = today - timedelta(days=2)
            tz = ZoneInfo("Asia/Shanghai")
            x_ts = int(datetime(x_day.year, x_day.month, x_day.day, 10, 0, tzinfo=tz).timestamp())
            csv_path = tmp_path / "hlth_center_fitness_data.csv"
            csv_path.write_text(
                "Uid,Sid,Key,Time,Value,UpdateTime\n"
                f'1,w,day_steps,{x_ts},"{{""steps"": 9500}}",{x_ts}\n'
                f'1,w,steps,{x_ts + 60},"{{""steps"": 1200}}",{x_ts + 60}\n'
                f'1,w,dynamic,{x_ts + 120},"{{""steps"": 800}}",{x_ts + 120}\n',
                encoding="utf-8",
            )
            imp = await plugin.import_xiaomi_archive(str(csv_path))
            assert imp.ok is True
            x_summ = await plugin.invoke_tool(
                "hc_get_summary", {"start_date": x_day.isoformat(), "end_date": x_day.isoformat()}
            )
            assert x_summ["daily_metrics"][0]["steps"] == 9500

            # 6. WebDAV pagination (>40 files) advances across successive syncs, and on_config_changed manages polling
            total_files = 45
            responses_xml = "".join(
                f"<D:response><D:href>/dav/NekoHealth/day_{i:02d}.json</D:href><D:propstat><D:prop><D:getetag>\"e{i}\"</D:getetag></D:prop></D:propstat></D:response>"
                for i in range(total_files)
            )
            xml_body = f'<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">{responses_xml}</D:multistatus>'

            def dav_handler(request: httpx.Request) -> httpx.Response:
                if request.method == "PROPFIND":
                    return httpx.Response(207, text=xml_body)
                idx = int(request.url.path.rsplit("day_", 1)[-1].removesuffix(".json"))
                d = (today - timedelta(days=idx + 10)).isoformat()
                return httpx.Response(200, json={"date": d, "steps": 1000 + idx})

            mock_outbound(monkeypatch, plugin.ctx.http, dav_handler, dns={"dav.jianguoyun.com": ["1.1.1.1"]})
            await host.configure(
                HEALTH,
                {
                    "sync_mode": "webdav",
                    "pull_interval_minutes": 15,
                    "webdav_url": "https://dav.jianguoyun.com/dav/NekoHealth/",
                    "webdav_username": "u@example.com",
                    "webdav_password": "secret-password-123",
                },
                [],
            )
            assert plugin._poll_task is not None and not plugin._poll_task.done()

            s1 = await host.action(HEALTH, "sync_now")
            assert s1["ok"] is True and s1["data"]["imported_files"] == 40 and s1["data"]["remaining"] == 5
            s2 = await host.action(HEALTH, "sync_now")
            assert s2["ok"] is True and s2["data"]["imported_files"] == 5 and s2["data"]["remaining"] == 0

            await host.configure(HEALTH, {"pull_interval_minutes": 0}, [])
            assert plugin._poll_task is None
        finally:
            await host.close()

    asyncio.run(scenario())


def test_android_health_redacts_errors_before_truncation_and_drains_writes_on_unload(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, HEALTH, "local")
            vault_secret = "webdav-super-secret-password-98765"
            await host.configure(
                HEALTH,
                {
                    "sync_mode": "webdav",
                    "webdav_url": "https://dav.jianguoyun.com/dav/NekoHealth/",
                    "webdav_username": "u@example.com",
                    "webdav_password": vault_secret,
                },
                [],
            )
            # Secret spanning the 300-char truncation cutoff must be redacted BEFORE truncation.
            api_key = "sk-proj-1234567890abcdefghijKLMNOPQRST"
            plugin._record_sync_error(ValueError(("e" * 285) + " " + api_key + " tail"))
            assert "sk-proj-1234" not in plugin._last_sync_error
            assert "[已脱敏]" in plugin._last_sync_error

            plugin._record_sync_error(ValueError(f"failed with {vault_secret}"))
            assert vault_secret not in plugin._last_sync_error
            assert "[已脱敏]" in plugin._last_sync_error

            # on_unload() must wait for an in-flight webhook SQLite write thread to finish.
            started = asyncio.Event()
            release = threading.Event()
            finished = threading.Event()
            loop = asyncio.get_running_loop()
            orig_ingest = plugin.store.ingest_json

            def slow_ingest(*args, **kwargs):
                loop.call_soon_threadsafe(started.set)
                assert release.wait(timeout=5)
                try:
                    return orig_ingest(*args, **kwargs)
                finally:
                    finished.set()

            monkeypatch.setattr(plugin.store, "ingest_json", slow_ingest)
            hook_task = asyncio.create_task(
                plugin.handle_webhook(webhook({"date": DAY, "steps": 4321}))
            )
            await asyncio.wait_for(started.wait(), timeout=3)
            unload_task = asyncio.create_task(plugin.on_unload())
            await asyncio.sleep(0.05)
            assert not unload_task.done()
            release.set()
            await asyncio.wait_for(unload_task, timeout=3)
            assert finished.is_set()
            res = await asyncio.wait_for(hook_task, timeout=3)
            assert res["ok"] is True and res["days"] == 1
        finally:
            await host.close()

    asyncio.run(scenario())
