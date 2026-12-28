"""Protocol normalizers for `neko_simple_v1` and Android Health Connect / Gadgetbridge JSON."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class InputError(ValueError):
    """Raised when an incoming health payload violates schema or value bounds."""


METRIC_BOUNDS: dict[str, tuple[float, float]] = {
    "steps": (0, 300_000),
    "active_energy_kcal": (0, 30_000),
    "resting_heart_rate": (25, 220),
    "avg_heart_rate": (25, 240),
    "hrv_ms": (1, 500),
    "spo2_pct": (50, 100),
    "weight_kg": (20, 300),
}

WORKOUT_TYPE_MAP = {
    "running": "running",
    "run": "running",
    "outdoor_running": "running",
    "indoor_running": "running",
    "treadmill": "running",
    "跑步": "running",
    "walking": "walking",
    "walk": "walking",
    "步行": "walking",
    "健走": "walking",
    "cycling": "cycling",
    "biking": "cycling",
    "bike": "cycling",
    "骑行": "cycling",
    "swimming": "swimming",
    "swim": "swimming",
    "游泳": "swimming",
    "strength": "strength",
    "weightlifting": "strength",
    "力量训练": "strength",
    "hiking": "hiking",
    "徒步": "hiking",
    "hiit": "hiit",
    "yoga": "yoga",
    "瑜伽": "yoga",
}


def timezone_of(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo((name or "Asia/Shanghai").strip() or "Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def day_of(raw: str, tz: ZoneInfo | None = None) -> date:
    text = (raw or "").strip()
    if len(text) == 10:
        try:
            return date.fromisoformat(text)
        except ValueError as exc:
            raise InputError(f"无效日期：{raw}") from exc
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None and tz is not None:
            dt = dt.astimezone(tz)
        return dt.date()
    except ValueError as exc:
        raise InputError(f"无效时间戳：{raw}") from exc


def _num(value: Any, low: float, high: float, *, as_int: bool = False) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not (low <= num <= high):
        return None
    return int(round(num)) if as_int else round(num, 2)


def normalize_workout_type(raw: Any) -> str:
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return WORKOUT_TYPE_MAP.get(key, "other")


def workout_dedup_key(day: str, wtype: str, start_at: str, duration_min: float) -> str:
    raw = f"{day}|{wtype}|{start_at}|{round(duration_min, 1)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass
class NormalizedBundle:
    daily: dict[str, dict[str, Any]] = field(default_factory=dict)
    sleep: dict[str, dict[str, Any]] = field(default_factory=dict)
    workouts: list[dict[str, Any]] = field(default_factory=list)


def _ingest_simple_entry(entry: dict[str, Any], bundle: NormalizedBundle, tz: ZoneInfo) -> None:
    raw_day = entry.get("date") or entry.get("day")
    if not isinstance(raw_day, str) or not raw_day.strip():
        raise InputError("neko_simple_v1 记录缺少 date 字段")
    day_str = day_of(raw_day, tz).isoformat()

    metrics_row = bundle.daily.setdefault(day_str, {})
    for key, (low, high) in METRIC_BOUNDS.items():
        if key in entry:
            val = _num(entry[key], low, high, as_int=(key == "steps"))
            if val is not None:
                metrics_row[key] = val

    sleep_raw = entry.get("sleep")
    if isinstance(sleep_raw, dict):
        deep = _num(sleep_raw.get("deep_hours"), 0, 24)
        core = _num(sleep_raw.get("core_hours") if "core_hours" in sleep_raw else sleep_raw.get("light_hours"), 0, 24)
        rem = _num(sleep_raw.get("rem_hours"), 0, 24)
        awake = _num(sleep_raw.get("awake_hours"), 0, 24)
        total = _num(sleep_raw.get("total_sleep_hours") or sleep_raw.get("total_hours"), 0, 24)
        if total is None:
            parts = [v for v in (deep, core, rem) if v is not None]
            if parts:
                total = round(sum(parts), 2)
        if total is not None and total > 0:
            eff = _num(sleep_raw.get("efficiency_pct"), 1, 100)
            if eff is None and awake is not None and (total + awake) > 0:
                eff = round(100.0 * total / (total + awake), 1)
            bundle.sleep[day_str] = {
                "total_sleep_hours": total,
                "deep_hours": deep,
                "core_hours": core,
                "rem_hours": rem,
                "awake_hours": awake,
                "efficiency_pct": eff,
                "bedtime_at": sleep_raw.get("bedtime_at") if isinstance(sleep_raw.get("bedtime_at"), str) else None,
                "wakeup_at": sleep_raw.get("wakeup_at") if isinstance(sleep_raw.get("wakeup_at"), str) else None,
            }

    for w in entry.get("workouts") or ():
        if not isinstance(w, dict):
            continue
        dur = _num(w.get("duration_min") or w.get("duration_minutes"), 0.5, 1440)
        if dur is None:
            continue
        wtype = normalize_workout_type(w.get("workout_type") or w.get("type"))
        start_at = str(w.get("start_at") or w.get("start") or f"{day_str}T08:00:00")
        wday = day_of(start_at, tz).isoformat() if len(start_at) >= 10 else day_str
        bundle.workouts.append(
            {
                "dedup_key": workout_dedup_key(wday, wtype, start_at, float(dur)),
                "day": wday,
                "workout_type": wtype,
                "start_at": start_at,
                "duration_min": float(dur),
                "distance_km": _num(w.get("distance_km"), 0, 500),
                "energy_kcal": _num(w.get("energy_kcal") or w.get("active_energy_kcal"), 0, 15_000),
                "avg_hr": _num(w.get("avg_hr") or w.get("avg_heart_rate"), 30, 240),
            }
        )


def _ingest_health_connect_records(records: list[dict[str, Any]], bundle: NormalizedBundle, tz: ZoneInfo) -> None:
    """Normalize Android Health Connect / Gadgetbridge JSON record arrays into neko_simple_v1."""
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rtype = str(rec.get("recordType") or rec.get("type") or "").strip()
        ts = str(rec.get("endTime") or rec.get("time") or rec.get("startTime") or "").strip()
        if not ts:
            continue
        day_str = day_of(ts, tz).isoformat()
        row = bundle.daily.setdefault(day_str, {})
        if rtype == "StepsRecord":
            count = _num(rec.get("count"), 0, 300_000, as_int=True)
            if count is not None:
                row["steps"] = int(row.get("steps") or 0) + int(count)
        elif rtype == "ActiveCaloriesBurnedRecord":
            kcal = _num(rec.get("energyKcal") or (rec.get("energy") or {}).get("inKilocalories"), 0, 30_000)
            if kcal is not None:
                row["active_energy_kcal"] = round(float(row.get("active_energy_kcal") or 0.0) + float(kcal), 2)
        elif rtype == "RestingHeartRateRecord":
            bpm = _num(rec.get("beatsPerMinute"), 25, 220)
            if bpm is not None:
                row["resting_heart_rate"] = bpm
        elif rtype == "OxygenSaturationRecord":
            pct = _num(rec.get("percentage"), 50, 100)
            if pct is not None:
                row["spo2_pct"] = pct
        elif rtype == "HeartRateVariabilityRmssdRecord":
            ms = _num(rec.get("heartRateVariabilityMillis"), 1, 500)
            if ms is not None:
                row["hrv_ms"] = ms
        elif rtype == "SleepSessionRecord":
            stages = {"deep": 0.0, "core": 0.0, "rem": 0.0, "awake": 0.0}
            for st in rec.get("stages") or ():
                if not isinstance(st, dict):
                    continue
                s0, s1 = st.get("startTime"), st.get("endTime")
                if not (isinstance(s0, str) and isinstance(s1, str)):
                    continue
                try:
                    hrs = (datetime.fromisoformat(s1.replace("Z", "+00:00")) - datetime.fromisoformat(s0.replace("Z", "+00:00"))).total_seconds() / 3600.0
                except ValueError:
                    continue
                if hrs <= 0 or hrs > 24:
                    continue
                kind = str(st.get("stage") or "").lower()
                if "deep" in kind or kind == "5":
                    stages["deep"] += hrs
                elif "rem" in kind or kind == "6":
                    stages["rem"] += hrs
                elif "awake" in kind or kind in ("1", "7"):
                    stages["awake"] += hrs
                else:
                    stages["core"] += hrs
            total = round(stages["deep"] + stages["core"] + stages["rem"], 2)
            if total > 0:
                eff = round(100.0 * total / (total + stages["awake"]), 1) if (total + stages["awake"]) > 0 else None
                bundle.sleep[day_str] = {
                    "total_sleep_hours": total,
                    "deep_hours": round(stages["deep"], 2),
                    "core_hours": round(stages["core"], 2),
                    "rem_hours": round(stages["rem"], 2),
                    "awake_hours": round(stages["awake"], 2),
                    "efficiency_pct": eff,
                    "bedtime_at": rec.get("startTime"),
                    "wakeup_at": rec.get("endTime"),
                }
        elif rtype == "ExerciseSessionRecord":
            s0, s1 = rec.get("startTime"), rec.get("endTime")
            if isinstance(s0, str) and isinstance(s1, str):
                try:
                    dur = (datetime.fromisoformat(s1.replace("Z", "+00:00")) - datetime.fromisoformat(s0.replace("Z", "+00:00"))).total_seconds() / 60.0
                except ValueError:
                    continue
                if 0.5 <= dur <= 1440:
                    wtype = normalize_workout_type(rec.get("exerciseType"))
                    bundle.workouts.append(
                        {
                            "dedup_key": workout_dedup_key(day_str, wtype, s0, dur),
                            "day": day_str,
                            "workout_type": wtype,
                            "start_at": s0,
                            "duration_min": round(dur, 1),
                            "distance_km": _num(rec.get("distanceKm"), 0, 500),
                            "energy_kcal": _num(rec.get("energyKcal"), 0, 15_000),
                            "avg_hr": _num(rec.get("avgHeartRate"), 30, 240),
                        }
                    )


def parse_payload(payload: Any, *, tz_name: str = "Asia/Shanghai") -> NormalizedBundle:
    """Parse `neko_simple_v1` (single day or days array) or Android Health Connect JSON."""
    if not isinstance(payload, dict):
        raise InputError("健康数据载荷必须是 JSON 对象")
    tz = timezone_of(tz_name)
    bundle = NormalizedBundle()

    if isinstance(payload.get("records"), list):
        _ingest_health_connect_records(payload["records"], bundle, tz)
    elif isinstance(payload.get("days"), list):
        for item in payload["days"]:
            if isinstance(item, dict):
                _ingest_simple_entry(item, bundle, tz)
    else:
        _ingest_simple_entry(payload, bundle, tz)

    if not bundle.daily and not bundle.sleep and not bundle.workouts:
        raise InputError("未解析出有效的健康记录")
    return bundle
