"""Protocol normalizers for `neko_simple_v1` and Android Health Connect / Gadgetbridge JSON."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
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


def timezone_of(name: str | None) -> tzinfo:
    name = (name or "").strip() or "Asia/Shanghai"
    if name.upper() in ("UTC", "GMT", "Z"):
        return UTC
    offset = re.fullmatch(r"(?:UTC|GMT)?([+-])([0-9]{1,2})(?::([0-5][0-9]))?", name, re.I)
    if offset and int(offset[2]) < 24:
        delta = timedelta(hours=int(offset[2]), minutes=int(offset[3] or 0))
        return timezone(-delta if offset[1] == "-" else delta)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def _object(raw: Any, field_name: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise InputError(f"{field_name} 必须是 JSON 对象")
    return raw


def _objects(raw: Any, field_name: str) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise InputError(f"{field_name} 必须是由 JSON 对象组成的数组")
    return raw


def _parse_dt(raw: Any, tz: tzinfo) -> datetime | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise InputError("日期或时间戳必须是 ISO 8601 字符串")
    try:
        dt = datetime.fromisoformat(raw.strip())
        return dt.replace(tzinfo=tz) if dt.tzinfo is None else dt.astimezone(tz)
    except (ValueError, OverflowError) as exc:
        raise InputError("日期或时间戳无效，请使用 ISO 8601 格式") from exc


def _utc(dt: datetime) -> datetime:
    try:
        return dt.astimezone(UTC)
    except OverflowError as exc:
        raise InputError("时间戳超出有效范围") from exc


def _duration_hours(start: datetime | None, end: datetime | None) -> float:
    if start is None or end is None:
        raise InputError("睡眠或运动记录缺少开始或结束时间")
    hours = (_utc(end) - _utc(start)).total_seconds() / 3600
    if not 0 < hours <= 24:
        raise InputError("结束时间须晚于开始时间，且间隔不能超过 24 小时")
    return hours


def _num(value: Any, low: float, high: float, *, as_int: bool = False) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise InputError("健康指标必须是数字")
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise InputError("健康指标必须是数字") from exc
    if not math.isfinite(num) or not (low <= num <= high):
        raise InputError(f"健康指标必须在 {low} 到 {high} 之间")
    return int(round(num)) if as_int else round(num, 2)


def normalize_workout_type(raw: Any) -> str:
    if isinstance(raw, (dict, list)):
        raise InputError("运动类型必须是名称或编号")
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return WORKOUT_TYPE_MAP.get(key, "other")


def _record_key(rtype: str, rec: dict[str, Any], *fallback: str) -> str:
    metadata = _object(rec.get("metadata", {}), "metadata")
    for record_id in (metadata.get("id"), rec.get("id"), rec.get("recordId")):
        if record_id is None or record_id == "":
            continue
        if type(record_id) not in (str, int):
            raise InputError("记录 ID 必须是字符串或整数")
        fallback = ("id", str(record_id))
        break
    raw = json.dumps((rtype, *fallback), separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _source_origin(rec: dict[str, Any]) -> str:
    metadata = _object(rec.get("metadata", {}), "metadata")
    origin = (
        metadata.get("dataOrigin") or rec.get("dataOrigin") or metadata.get("sourceOrigin")
        or rec.get("sourceOrigin") or metadata.get("source") or rec.get("source")
        or rec.get("origin") or "default"
    )
    if isinstance(origin, dict):
        origin = origin.get("packageName") or origin.get("id") or origin.get("name")
    if not isinstance(origin, str):
        raise InputError("数据来源必须是名称或包含 packageName 的对象")
    return origin.strip() or "default"


def _record_updated_at(rec: dict[str, Any], tz: tzinfo) -> str | None:
    metadata = _object(rec.get("metadata", {}), "metadata")
    raw = metadata.get("lastModifiedTime")
    if raw is None:
        raw = rec.get("updatedAt", rec.get("lastModifiedTime", metadata.get("updatedAt")))
    dt = _parse_dt(raw, tz)
    # Without a source revision, use ingest order: a correction can move endTime backwards.
    return _utc(dt).isoformat() if dt else None


def workout_dedup_key(day: str, wtype: str, start: datetime, rec: dict[str, Any]) -> str:
    return _record_key("ExerciseSessionRecord", rec, day, wtype, _utc(start).isoformat())


PointVersion = tuple[str, str | None]


def point_version(previous: PointVersion | None, incoming: PointVersion) -> PointVersion | None:
    """Compare UTC sample times first; only revisions of the same sample compete."""
    if not previous or incoming[0] > previous[0]:
        return incoming
    if incoming[0] < previous[0] or (incoming[1] and previous[1] and incoming[1] < previous[1]):
        return None
    return incoming[0], incoming[1] or previous[1]


@dataclass
class NormalizedBundle:
    daily: dict[str, dict[str, Any]] = field(default_factory=dict)
    sleep: dict[str, dict[str, Any]] = field(default_factory=dict)
    workouts: list[dict[str, Any]] = field(default_factory=list)
    interval_records: list[dict[str, Any]] = field(default_factory=list)
    point_versions: dict[tuple[str, str], PointVersion] = field(default_factory=dict)

    def add_point(
        self, day: str, metric: str, value: float, timestamp: datetime | None, revision: str | None
    ) -> None:
        observed_at = _utc(timestamp).isoformat() if timestamp else revision
        if observed_at:
            key = (day, metric)
            version = point_version(self.point_versions.get(key), (observed_at, revision))
            if version is None:
                return
            self.point_versions[key] = version
        self.daily.setdefault(day, {})[metric] = value

    def add_sleep(self, key: str, day: str, row: dict[str, Any]) -> None:
        previous = self.sleep.get(key, {}).get("record_updated_at")
        revision = row.get("record_updated_at")
        if previous and revision and revision < previous:
            return
        self.sleep[key] = {"sleep_day": day, **row, "record_updated_at": revision or previous}


def _ingest_simple_entry(entry: dict[str, Any], bundle: NormalizedBundle, tz: tzinfo) -> None:
    raw_day = entry.get("date", entry.get("day"))
    day = _parse_dt(raw_day, tz)
    if day is None:
        raise InputError("neko_simple_v1 记录缺少 date 字段")
    day_str = day.date().isoformat()

    nested_metrics = _object(entry.get("metrics", {}), "metrics")
    aliases = {"resting_heart_rate": "resting_hr", "avg_heart_rate": "avg_hr"}
    timestamp = _parse_dt(entry.get("time", entry.get("timestamp")), tz)
    if timestamp is None and len(raw_day.strip()) > 10:
        timestamp = day
    revision = _record_updated_at(entry, tz)
    for key, (low, high) in METRIC_BOUNDS.items():
        raw_val = nested_metrics.get(key, entry.get(key))
        if raw_val is None and key in aliases:
            raw_val = nested_metrics.get(aliases[key], entry.get(aliases[key]))
        val = _num(raw_val, low, high, as_int=(key == "steps"))
        if val is None:
            continue
        if key in ("steps", "active_energy_kcal"):
            bundle.daily.setdefault(day_str, {})[key] = val
        else:
            bundle.add_point(day_str, key, val, timestamp, revision)

    if "sleep" in entry:
        sleep_raw = _object(entry["sleep"], "sleep")
        bedtime = _parse_dt(sleep_raw.get("bedtime_at", sleep_raw.get("start_at")), tz)
        wakeup = _parse_dt(sleep_raw.get("wakeup_at", sleep_raw.get("end_at")), tz)
        deep = _num(sleep_raw.get("deep_hours"), 0, 24)
        core = _num(sleep_raw.get("core_hours", sleep_raw.get("light_hours")), 0, 24)
        rem = _num(sleep_raw.get("rem_hours"), 0, 24)
        awake = _num(sleep_raw.get("awake_hours"), 0, 24)
        total = _num(sleep_raw.get("total_sleep_hours", sleep_raw.get("total_hours")), 0, 24)
        if total is None:
            parts = [v for v in (deep, core, rem) if v is not None]
            total = round(sum(parts) if parts else _duration_hours(bedtime, wakeup), 2)
        if not 0 < total <= 24:
            raise InputError("睡眠总时长必须大于 0 且不超过 24 小时")
        bundle.add_sleep(
            f"simple:{day_str}",
            day_str,
            {
                "total_sleep_hours": total,
                "deep_hours": deep,
                "core_hours": core,
                "rem_hours": rem,
                "awake_hours": awake,
                "efficiency_pct": _num(sleep_raw.get("efficiency_pct"), 1, 100),
                "bedtime_at": bedtime.isoformat() if bedtime else None,
                "wakeup_at": wakeup.isoformat() if wakeup else None,
                "record_updated_at": _record_updated_at(sleep_raw, tz) or revision,
            },
        )

    for w in _objects(entry.get("workouts", []), "workouts"):
        raw_dur = w.get("duration_min", w.get("duration_minutes"))
        if raw_dur is None and w.get("duration_sec") is not None:
            sec = _num(w.get("duration_sec"), 30, 86_400)
            raw_dur = sec / 60
        dur = _num(raw_dur, 0.5, 1440)
        if dur is None:
            raise InputError("workouts 中的运动记录缺少时长")
        wtype = normalize_workout_type(w.get("workout_type") or w.get("type"))
        start = _parse_dt(w.get("start_at", w.get("start", f"{day_str}T08:00:00")), tz)
        if start is None:
            raise InputError("运动开始时间无效")
        wday = start.date().isoformat()
        bundle.workouts.append(
            {
                "dedup_key": workout_dedup_key(wday, wtype, start, w),
                "record_updated_at": _record_updated_at(w, tz),
                "day": wday,
                "workout_type": wtype,
                "start_at": start.isoformat(),
                "duration_min": float(dur),
                "distance_km": _num(w.get("distance_km"), 0, 500),
                "energy_kcal": _num(w.get("energy_kcal", w.get("active_energy_kcal")), 0, 15_000),
                "avg_hr": _num(w.get("avg_hr", w.get("avg_heart_rate")), 30, 240),
            }
        )


def _sleep_segment(
    rec: dict[str, Any], start: datetime, end: datetime, tz: tzinfo
) -> dict[str, Any]:
    total = _duration_hours(start, end)
    row = {
        "bedtime_at": start.isoformat(),
        "wakeup_at": end.isoformat(),
        "record_updated_at": _record_updated_at(rec, tz),
    }
    stages = _objects(rec.get("stages", []), "stages")
    if stages:
        hours = {"deep": 0.0, "core": 0.0, "rem": 0.0, "awake": 0.0}
        for stage in stages:
            duration = _duration_hours(
                _parse_dt(stage.get("startTime"), tz), _parse_dt(stage.get("endTime"), tz)
            )
            kind = stage.get("stage")
            if type(kind) not in (str, int):
                raise InputError("stages 中的 stage 必须是睡眠分期名称或编号")
            kind = str(kind).lower()
            if "deep" in kind or kind == "5":
                hours["deep"] += duration
            elif "rem" in kind or kind == "6":
                hours["rem"] += duration
            elif "awake" in kind or kind in ("1", "7"):
                hours["awake"] += duration
            else:
                hours["core"] += duration
        total = hours["deep"] + hours["core"] + hours["rem"]
        if not 0 < total <= 24:
            raise InputError("睡眠分期中的睡眠时长必须大于 0 且不超过 24 小时")
        row.update({f"{key}_hours": round(value, 2) for key, value in hours.items()})
        row["efficiency_pct"] = round(100 * total / (total + hours["awake"]), 1)
    row["total_sleep_hours"] = round(total, 2)
    return row


POINT_METRICS = {
    "RestingHeartRateRecord": ("resting_heart_rate", "beatsPerMinute"),
    "OxygenSaturationRecord": ("spo2_pct", "percentage"),
    "HeartRateVariabilityRmssdRecord": ("hrv_ms", "heartRateVariabilityMillis"),
    "WeightRecord": ("weight_kg", "weight"),
}


def _ingest_health_connect_records(
    records: list[dict[str, Any]], bundle: NormalizedBundle, tz: tzinfo
) -> None:
    for rec in records:
        rtype = rec.get("recordType", rec.get("type"))
        if not isinstance(rtype, str) or not rtype.strip():
            raise InputError("records 中的记录缺少有效的 recordType")
        rtype = rtype.strip()
        if rtype not in POINT_METRICS and rtype not in (
            "StepsRecord", "ActiveCaloriesBurnedRecord", "SleepSessionRecord", "ExerciseSessionRecord"
        ):
            continue
        start = _parse_dt(rec.get("startTime"), tz)
        end = _parse_dt(rec.get("endTime"), tz)
        timestamp = end or _parse_dt(rec.get("time"), tz) or start
        if timestamp is None:
            raise InputError(f"{rtype} 缺少时间戳")
        day = timestamp.date().isoformat()
        if rtype in POINT_METRICS:
            metric, field_name = POINT_METRICS[rtype]
            raw_value = rec.get(field_name)
            if rtype == "WeightRecord":
                raw_value = rec.get("weightKg", raw_value)
                if isinstance(raw_value, dict):
                    raw_value = raw_value.get("inKilograms")
            value = _num(raw_value, *METRIC_BOUNDS[metric])
            if value is None:
                raise InputError(f"{rtype} 缺少 {field_name}")
            bundle.add_point(day, metric, value, timestamp, _record_updated_at(rec, tz))
        elif rtype in ("StepsRecord", "ActiveCaloriesBurnedRecord"):
            if rtype == "StepsRecord":
                metric = "steps"
                value = _num(rec.get("count"), *METRIC_BOUNDS[metric], as_int=True)
                if value is None:
                    raise InputError("步数记录缺少 count")
            else:
                metric = "active_energy_kcal"
                energy = rec.get("energyKcal", rec.get("energy"))
                if isinstance(energy, dict):
                    energy = energy.get("inKilocalories")
                if energy is None or isinstance(energy, (bool, dict, list)):
                    raise InputError("energy 必须是千卡数字或含 inKilocalories 的对象")
                value = _num(energy, *METRIC_BOUNDS[metric])
            key = _record_key(
                rtype, rec, _source_origin(rec),
                _utc(start or timestamp).isoformat(), _utc(end or timestamp).isoformat(),
            )
            bundle.interval_records.append(
                {
                    "dedup_key": key,
                    "record_updated_at": _record_updated_at(rec, tz),
                    "day": day,
                    "metric": metric,
                    "value": value,
                }
            )
        elif start is None or end is None:
            raise InputError(f"{rtype} 缺少 startTime 或 endTime")
        elif rtype == "SleepSessionRecord":
            key = _record_key(rtype, rec, day, _utc(start).isoformat(), _utc(end).isoformat())
            bundle.add_sleep(key, day, _sleep_segment(rec, start, end, tz))
        elif rtype == "ExerciseSessionRecord":
            duration = _duration_hours(start, end) * 60
            if duration < 0.5:
                raise InputError("运动时长不能少于 30 秒")
            wtype = normalize_workout_type(rec.get("exerciseType"))
            day = start.date().isoformat()
            bundle.workouts.append(
                {
                    "dedup_key": workout_dedup_key(day, wtype, start, rec),
                    "record_updated_at": _record_updated_at(rec, tz),
                    "day": day,
                    "workout_type": wtype,
                    "start_at": start.isoformat(),
                    "duration_min": round(duration, 1),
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

    if "records" in payload:
        _ingest_health_connect_records(_objects(payload["records"], "records"), bundle, tz)
    elif "days" in payload:
        for item in _objects(payload["days"], "days"):
            _ingest_simple_entry(item, bundle, tz)
    else:
        _ingest_simple_entry(payload, bundle, tz)

    if not bundle.daily and not bundle.sleep and not bundle.workouts and not bundle.interval_records:
        raise InputError("未解析出有效的健康记录")
    return bundle
