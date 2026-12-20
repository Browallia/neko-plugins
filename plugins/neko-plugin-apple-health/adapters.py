"""Normalize Apple Health input into daily metrics, workouts and sleep."""

import hashlib
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import groupby
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

METRICS = {
    "steps": (0, 300000),
    "active_energy_kcal": (0, 30000),
    "basal_energy_kcal": (0, 15000),
    "exercise_minutes": (0, 1440),
    "stand_hours": (0, 24),
    "resting_heart_rate": (25, 250),
    "avg_heart_rate": (25, 250),
    "min_heart_rate": (25, 250),
    "max_heart_rate": (25, 250),
    "hrv_ms": (0, 1000),
    "spo2_pct": (40, 100),
    "respiratory_rate": (2, 100),
    "weight_kg": (20, 300),
    "body_fat_pct": (2, 70),
}
CUMULATIVE = frozenset(list(METRICS)[:5])
INTEGERS = {"steps", "exercise_minutes", "stand_hours"}
WORKOUT_TYPES = {
    "run": "running",
    "running": "running",
    "trailrunning": "running",
    "cycling": "cycling",
    "bike": "cycling",
    "biking": "cycling",
    "swimming": "swimming",
    "swim": "swimming",
    "functionalstrengthtraining": "strength",
    "traditionalstrengthtraining": "strength",
    "strengthtraining": "strength",
    "strength": "strength",
    "walk": "walking",
    "walking": "walking",
    "hiking": "hiking",
    "highintensityintervaltraining": "hiit",
    "hiit": "hiit",
    "yoga": "yoga",
    "跑步": "running",
    "室内跑步": "running",
    "户外跑步": "running",
    "越野跑": "running",
    "步行": "walking",
    "室内步行": "walking",
    "户外步行": "walking",
    "健走": "walking",
    "骑行": "cycling",
    "室内骑行": "cycling",
    "户外骑行": "cycling",
    "单车": "cycling",
    "游泳": "swimming",
    "泳池游泳": "swimming",
    "开放水域游泳": "swimming",
    "力量训练": "strength",
    "功能性力量训练": "strength",
    "传统力量训练": "strength",
    "徒步": "hiking",
    "徒步旅行": "hiking",
    "远足": "hiking",
    "高强度间歇训练": "hiit",
    "高强度间歇训练hiit": "hiit",
    "瑜伽": "yoga",
}
METRIC_NAMES = {
    "step_count": "steps",
    "active_energy": "active_energy_kcal",
    "active_energy_burned": "active_energy_kcal",
    "basal_energy_burned": "basal_energy_kcal",
    "basal_energy": "basal_energy_kcal",
    "apple_exercise_time": "exercise_minutes",
    "apple_stand_hour": "stand_hours",
    "stand_hours": "stand_hours",
    "resting_heart_rate": "resting_heart_rate",
    "heart_rate": "avg_heart_rate",
    "heart_rate_variability": "hrv_ms",
    "heart_rate_variability_sdnn": "hrv_ms",
    "blood_oxygen_saturation": "spo2_pct",
    "oxygen_saturation": "spo2_pct",
    "respiratory_rate": "respiratory_rate",
    "weight_body_mass": "weight_kg",
    "body_mass": "weight_kg",
    "body_fat_percentage": "body_fat_pct",
}
UNITS = {
    "energy": {
        "kcal": 1,
        "cal": 0.001,
        "kj": 1 / 4.184,
        "j": 1 / 4184,
        "calorie": 1,
        "calories": 1,
        "kilocalorie": 1,
        "kilocalories": 1,
    },
    "distance": {"km": 1, "mi": 1.609344, "m": 0.001, "yd": 0.0009144, "ft": 0.0003048},
    "time": {
        "s": 1,
        "sec": 1,
        "secs": 1,
        "second": 1,
        "seconds": 1,
        "min": 60,
        "minutes": 60,
        "minute": 60,
        "h": 3600,
        "hr": 3600,
        "hours": 3600,
        "hour": 3600,
        "ms": 0.001,
    },
    "weight": {
        "kg": 1,
        "lb": 0.45359237,
        "lbs": 0.45359237,
        "g": 0.001,
        "st": 6.35029318,
    },
    "percent": {"%": 1, "percent": 1, "fraction": 100, "ratio": 100},
    "rate": {"count/min": 1, "bpm": 1, "breaths/min": 1, "rpm": 1, "1/min": 1},
    "count": {"count": 1, "counts": 1, "steps": 1, "hr": 1, "h": 1, "hours": 1},
    "stand": {"count": 1, "counts": 1, "h": 1, "hr": 1, "hour": 1, "hours": 1},
}
METRIC_UNITS = {
    "active_energy_kcal": ("energy", "kcal"),
    "basal_energy_kcal": ("energy", "kcal"),
    "exercise_minutes": ("time", "min"),
    "stand_hours": ("stand", "h"),
    "resting_heart_rate": ("rate", "bpm"),
    "avg_heart_rate": ("rate", "bpm"),
    "min_heart_rate": ("rate", "bpm"),
    "max_heart_rate": ("rate", "bpm"),
    "respiratory_rate": ("rate", "bpm"),
    "hrv_ms": ("time", "ms"),
    "spo2_pct": ("percent", "%"),
    "body_fat_pct": ("percent", "%"),
    "weight_kg": ("weight", "kg"),
    "steps": ("count", "count"),
}
SLEEP_STAGES = {
    "asleep": "asleep",
    "asleepunspecified": "asleep",
    "asleepcore": "core",
    "core": "core",
    "asleepdeep": "deep",
    "deep": "deep",
    "asleeprem": "rem",
    "rem": "rem",
    "awake": "awake",
    "inbed": "in_bed",
}
OFFSET_SPACE = re.compile(r"(?<=\d) +(?=[+-]\d{2}:?\d{2}$)")


class InputError(ValueError):
    """Input errors safe to return without exposing the payload."""


@dataclass
class Batch:
    source: str
    metrics: dict = field(default_factory=dict)
    workouts: list = field(default_factory=list)
    sleep: dict = field(default_factory=dict)
    skipped: int = 0

    def metric_rows(self):
        return self.metrics.items()

    def workout_rows(self):
        return iter(self.workouts)

    def sleep_rows(self):
        return self.sleep.items()


def object_of(value):
    if not isinstance(value, dict):
        raise InputError("需要 JSON 对象")
    return value


def array_of(value):
    if not isinstance(value, list):
        raise InputError("需要 JSON 数组")
    return value


def day_of(value):
    if not isinstance(value, str):
        raise InputError("日期须为 YYYY-MM-DD")
    try:
        day = date.fromisoformat(value)
        if day.isoformat() == value and 1900 <= day.year <= 9998:
            return day
    except ValueError:
        pass
    raise InputError("日期须为 YYYY-MM-DD")


def timezone_of(value):
    if not isinstance(value, str) or len(value) > 128:
        raise InputError("时区须为 IANA 名称")
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise InputError("时区须为 IANA 名称") from None


def instant(value, zone):
    if not isinstance(value, str) or len(value) > 64:
        raise InputError("无效时间戳")
    try:
        parsed = datetime.fromisoformat(OFFSET_SPACE.sub("", value.strip()))
        if not 1900 <= parsed.year <= 9998:
            raise ValueError
        return (
            parsed.replace(tzinfo=zone)
            if parsed.tzinfo is None
            else parsed.astimezone(zone)
        )
    except (ValueError, OverflowError):
        raise InputError("无效时间戳") from None


def number(value, low, high):
    if type(value) not in (float, int, str):
        raise InputError("无效数值")
    try:
        result = float(value)
    except (ValueError, OverflowError):
        raise InputError("无效数值") from None
    if not math.isfinite(result) or not low <= result <= high:
        raise InputError("数值超出范围")
    return result


def first(row, *keys, default=None):
    return next((row[key] for key in keys if row.get(key) is not None), default)


def quantity(value, dimension, default, units=None):
    if isinstance(value, dict):
        units = first(value, "units", "unit", default=units)
        value = first(value, "qty", "value", "Avg", "avg", "average", "sum", "total")
    if units is not None and not isinstance(units, str):
        raise InputError("不支持的单位")
    unit = (units or default).strip()
    unit = "kcal" if dimension == "energy" and unit == "Cal" else unit.lower()
    scale = UNITS[dimension].get(unit)
    if scale is None:
        raise InputError("不支持的单位")
    return number(value, 0, 1e12) * scale / UNITS[dimension][default]


def metric_value(key, value, units=None, *, aggregate=False):
    dimension, default = METRIC_UNITS[key]
    result = quantity(value, dimension, default, units)
    if aggregate and dimension == "percent" and 0 < result <= 1:
        result *= 100
    if aggregate and key in {"exercise_minutes", "stand_hours"}:
        return number(result, 0, METRICS[key][1])
    return metric_bound(key, result)


def metric_bound(key, value):
    result = number(value, *METRICS[key])
    return int(round(result)) if key in INTEGERS else round(result, 5)


def workout_kind(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise InputError("无效体能训练类型")
    label = "".join(c for c in value.lower() if c.isalnum()).removeprefix(
        "hkworkoutactivitytype"
    )
    return WORKOUT_TYPES.get(label, "other")


def workout(row, zone):
    row = object_of(row)
    raw = first(
        row, "workout_type", "workoutActivityType", "name", "type", "activityType"
    )
    kind = workout_kind(raw)
    try:
        raw.encode()
    except UnicodeEncodeError:
        raise InputError("无效体能训练类型") from None
    start = instant(first(row, "start_at", "start", "startDate"), zone)
    end = instant(first(row, "end_at", "end", "endDate"), zone)
    elapsed = end.timestamp() - start.timestamp()
    number(elapsed, 1, 30 * 86400)
    duration = first(row, "duration_sec", "duration")
    duration = (
        elapsed
        if duration is None
        else quantity(duration, "time", "s", row.get("durationUnit"))
    )
    duration = round(number(duration, 1, 30 * 86400))
    distance = first(row, "distance_km", "distance", "totalDistance")
    energy = first(
        row,
        "active_energy_kcal",
        "activeEnergyBurned",
        "activeEnergy",
        "totalEnergyBurned",
    )
    avg_hr = first(row, "avg_heart_rate", "averageHeartRate", "avgHeartRate")
    max_hr = first(row, "max_heart_rate", "maxHeartRate")
    if isinstance(heart := row.get("heartRate"), dict):
        avg_hr = first(heart, "avg", "Avg", "average", default=avg_hr)
        max_hr = first(heart, "max", "Max", "maximum", default=max_hr)
    elif isinstance(heart, list):
        heart_values = {"avg": [], "max": []}
        for sample in heart:
            if not isinstance(sample, dict):
                continue
            for label, alternate in (("avg", "average"), ("max", "maximum")):
                try:
                    value = first(sample, label, label.title(), alternate, "qty")
                    heart_values[label].append(number(value, 25, 250))
                except InputError:
                    continue
        if avg_hr is None and heart_values["avg"]:
            avg_hr = sum(heart_values["avg"]) / len(heart_values["avg"])
        if max_hr is None and heart_values["max"]:
            max_hr = max(heart_values["max"])
    external_id = first(row, "id", "uuid", "external_id")
    if isinstance(external_id, str):
        external_id = external_id[:128].encode(errors="ignore").decode() or None
    key_type = (
        raw.casefold().removeprefix("hkworkoutactivitytype")
        if kind == "other"
        else kind
    )
    dedup = digest(
        f"{key_type}|{int(start.timestamp() // 60)}|{int((duration + 30) // 60)}"
    )
    result = {
        "dedup_key": dedup,
        "external_id": external_id if isinstance(external_id, str) else None,
        "workout_day": start.date().isoformat(),
        "workout_type": kind,
        "raw_type": raw,
        "start_at": start.isoformat(),
        "end_at": end.isoformat(),
        "duration_sec": duration,
    }
    for key, value, dim, default, units, bound in (
        (
            "distance_km",
            distance,
            "distance",
            "km",
            row.get("totalDistanceUnit"),
            (0, 5000),
        ),
        (
            "active_energy_kcal",
            energy,
            "energy",
            "kcal",
            row.get("totalEnergyBurnedUnit"),
            (0, 50000),
        ),
        ("avg_heart_rate", avg_hr, "rate", "bpm", None, (25, 250)),
        ("max_heart_rate", max_hr, "rate", "bpm", None, (25, 250)),
    ):
        if value is not None:
            try:
                result[key] = round(
                    number(quantity(value, dim, default, units), *bound), 5
                )
            except InputError:
                # Preserve the valid training record when an optional sensor field is dirty.
                continue
    if result.get("distance_km") and kind in {"running", "walking"}:
        result["avg_pace_sec_per_km"] = round(duration / result["distance_km"], 1)
    return result


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def sleep_summary(day, row, zone):
    row = object_of(row)
    start = first(row, "start_at", "bedtime_at", "sleepStart", "start")
    end = first(row, "end_at", "wakeup_at", "sleepEnd", "end")
    start = instant(start, zone) if start is not None else None
    end = instant(end, zone) if end is not None else None
    if start and end:
        number(end.timestamp() - start.timestamp(), 1, 48 * 3600)
    day = end.date().isoformat() if end else day_of(day).isoformat()
    total = first(row, "total_hours", "total_sleep_hours", "totalSleep")
    result = {
        "sleep_day": day,
        "bedtime_at": start.isoformat() if start else None,
        "wakeup_at": end.isoformat() if end else None,
    }
    for key, other in (
        ("in_bed_hours", "inBed"),
        ("deep_hours", "deep"),
        ("core_hours", "core"),
        ("rem_hours", "rem"),
        ("awake_hours", "awake"),
    ):
        if (value := first(row, key, other)) is not None:
            result[key] = number(value, 0, 24)
    if total is None:
        stages = ("deep_hours", "core_hours", "rem_hours")
        if not any(key in result for key in stages) and row.get("asleep") is None:
            raise InputError("缺少总睡眠时长")
        total = sum(result.get(key, 0) for key in stages) + number(
            first(row, "asleep", default=0), 0, 24
        )
    total = result["total_sleep_hours"] = number(total, 0, 24)
    in_bed = result.get("in_bed_hours")
    if in_bed and in_bed >= total:
        result["efficiency_pct"] = round(100 * total / in_bed, 2)
    elif not in_bed and result.get("awake_hours") is not None:
        denom = total + result["awake_hours"]
        if denom > 0:
            result["efficiency_pct"] = round(100 * total / denom, 2)
    result["dedup_key"] = digest(f"{day}|{result['bedtime_at']}|{result['wakeup_at']}")
    return result


def sleep_segment(stage, start, end, zone):
    if not isinstance(stage, str):
        raise InputError("未知睡眠分期")
    key = "".join(c for c in stage.lower() if c.isalnum()).removeprefix(
        "hkcategoryvaluesleepanalysis"
    )
    stage = SLEEP_STAGES.get(key)
    if stage is None:
        raise InputError("未知睡眠分期")
    start, end = instant(start, zone), instant(end, zone)
    number(end.timestamp() - start.timestamp(), 1, 24 * 3600)
    return stage, start.timestamp(), end.timestamp()


def sleep_episodes(segments):
    """Link consecutive stages and union overlapping observations of each stage."""
    totals = defaultdict(float)
    ends = {}
    first_asleep, last_asleep, coverage_end = None, None, None
    for stage, start, end in segments:
        if coverage_end is not None and start - coverage_end > 90 * 60:
            if first_asleep is not None:
                yield first_asleep, last_asleep, totals
            totals = defaultdict(float)
            ends = {}
            first_asleep, last_asleep, coverage_end = None, None, None
        coverage_end = max(end, coverage_end) if coverage_end is not None else end
        asleep = stage not in {"in_bed", "awake"}
        if asleep:
            first_asleep = start if first_asleep is None else first_asleep
            last_asleep = max(last_asleep, end) if last_asleep is not None else end
        for key in (stage, "total") if asleep else (stage,):
            totals[key] += max(0, end - max(start, ends.get(key, start)))
            ends[key] = max(end, ends.get(key, end))
    if first_asleep is not None:
        yield first_asleep, last_asleep, totals


def sleep_from_segments(segments, zone):
    """Summarize sorted episodes by the actual local day on which sleep ended."""

    def timestamp(seconds):
        return datetime.fromtimestamp(seconds, UTC).astimezone(zone)

    episodes = sleep_episodes(segments)
    for day, records in groupby(
        episodes, key=lambda row: timestamp(row[1]).date().isoformat()
    ):
        totals = defaultdict(float)
        first_asleep = None
        for start, end, stages in records:
            last_asleep = end
            first_asleep = start if first_asleep is None else first_asleep
            for stage, duration in stages.items():
                totals[stage] += duration
        row = {
            f"{stage}_hours": round(totals[stage] / 3600, 5)
            for stage in ("in_bed", "deep", "core", "rem", "awake")
            if stage in totals
        }
        row["total_hours"] = round(totals["total"] / 3600, 5)
        row["start_at"] = timestamp(first_asleep).isoformat()
        row["end_at"] = timestamp(last_asleep).isoformat()
        try:
            yield day, sleep_summary(day, row, zone)
        except InputError:
            yield day, None


def add_workouts(batch, rows, zone):
    for row in array_of(rows):
        try:
            batch.workouts.append(workout(row, zone))
        except InputError:
            batch.skipped += 1


def simple(payload, zone):
    batch = Batch("shortcut")
    day = day_of(payload.get("date")).isoformat()
    for key, value in object_of(first(payload, "metrics", default={})).items():
        if key not in METRICS or value is None:
            continue
        try:
            batch.metrics.setdefault(day, {})[key] = metric_value(key, value)
        except InputError:
            batch.skipped += 1
    if (row := payload.get("sleep")) is not None:
        try:
            row = object_of(row)
            summary = sleep_summary(first(row, "sleep_day", default=day), row, zone)
            batch.sleep[summary["sleep_day"]] = summary
        except InputError:
            batch.skipped += 1
    add_workouts(batch, first(payload, "workouts", default=[]), zone)
    return batch


def metric_reduce(key, values):
    if key in CUMULATIVE:
        result = sum(values)
    elif key == "min_heart_rate":
        result = min(values)
    elif key == "max_heart_rate":
        result = max(values)
    elif key in {"weight_kg", "body_fat_pct"}:
        result = values[-1]
    else:
        result = sum(values) / len(values)
    return metric_bound(key, result)


def hae(payload, zone):
    batch = Batch("hae")
    data = object_of(payload.get("data"))
    add_workouts(batch, first(data, "workouts", default=[]), zone)
    samples = defaultdict(dict)
    segments = []
    for metric in array_of(first(data, "metrics", default=[])):
        if not isinstance(metric, dict) or not isinstance(
            name := metric.get("name"), str
        ):
            batch.skipped += 1
            continue
        key = METRIC_NAMES.get(name)
        if not key and name != "sleep_analysis":
            continue
        for row in array_of(first(metric, "data", default=[])):
            try:
                row = object_of(row)
                stamp = first(row, "date", "startDate", "start", "sleepStart")
                if name == "sleep_analysis":
                    if (
                        stage := first(row, "stage", "value", "sleepPhase")
                    ) is not None:
                        segments.append(
                            sleep_segment(
                                stage,
                                stamp,
                                first(row, "endDate", "end", "sleepEnd"),
                                zone,
                            )
                        )
                    else:
                        day = instant(stamp, zone).date().isoformat() if stamp else None
                        summary = sleep_summary(day, row, zone)
                        sleep_day = summary["sleep_day"]
                        current = batch.sleep.get(sleep_day)
                        if (
                            current is None
                            or summary["total_sleep_hours"]
                            >= current["total_sleep_hours"]
                        ):
                            batch.sleep[sleep_day] = summary
                    continue
                when = instant(stamp, zone)
                day = when.date().isoformat()
                units = first(row, "units", "unit", default=metric.get("units"))
                value = metric_value(key, row, units, aggregate=True)
                samples[day, key][when.timestamp(), value] = value
                if key == "avg_heart_rate":
                    for label in ("min", "max"):
                        if (value := first(row, label, label.title())) is not None:
                            stat = f"{label}_heart_rate"
                            value = metric_value(stat, value, units)
                            samples[day, stat][when.timestamp(), value] = value
            except InputError:
                batch.skipped += 1
    for (day, key), values in samples.items():
        try:
            batch.metrics.setdefault(day, {})[key] = metric_reduce(
                key, [values[index] for index in sorted(values)]
            )
        except InputError:
            batch.skipped += 1
    for day, summary in sleep_from_segments(
        sorted(segments, key=lambda row: row[1]), zone
    ):
        if summary:
            batch.sleep.setdefault(day, summary)
        else:
            batch.skipped += 1
    return batch


def parse_payload(payload, requested, default_zone):
    payload = object_of(payload)
    zone = first(payload, "timezone")
    zone = timezone_of(zone) if zone is not None else default_zone
    schema = payload.get("schema")
    if schema is not None and (
        not isinstance(schema, str) or schema not in {"neko_simple_v1", "hae_v2"}
    ):
        raise InputError("不支持的 schema")
    if requested == "auto":
        requested = {"neko_simple_v1": "simple", "hae_v2": "hae"}.get(
            schema, "hae" if "data" in payload else "simple"
        )
    if requested == "hae" and schema != "neko_simple_v1":
        return hae(payload, zone)
    if requested in {"simple", "neko_v1"} and schema != "hae_v2":
        return simple(payload, zone)
    raise InputError("format 须匹配 simple、hae 或 neko_v1，默认 auto")
