"""Streaming parser for Xiaomi Privacy Center (`account.xiaomi.com`) CSV and ZIP exports."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import zipfile
import zlib
from collections import defaultdict
from contextlib import ExitStack
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

from .adapters import (
    METRIC_BOUNDS,
    NormalizedBundle,
    normalize_workout_type,
    timezone_of,
    workout_dedup_key,
)

MAX_CSV_BYTES = 128 * 1024 * 1024
MAX_ROWS = 500_000
FITNESS_CSV = "hlth_center_fitness_data.csv"
SPORT_CSV = "hlth_center_sport_record.csv"
READINGS = {
    "heart_rate": ("avg_heart_rate", "bpm"),
    "single_heart_rate": ("avg_heart_rate", "bpm"),
    "resting_heart_rate": ("resting_heart_rate", "bpm"),
    "spo2": ("spo2_pct", "spo2"),
    "single_spo2": ("spo2_pct", "spo2"),
}


def _ts_to_local(ts_raw: Any, tz: tzinfo) -> datetime | None:
    try:
        val = float(ts_raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if val > 1e12:
        val /= 1000.0
    if not 946_684_800 <= val <= 4_102_444_800:
        return None
    return datetime.fromtimestamp(val, tz)


def _csv_number(value: Any, row: int) -> float:
    try:
        number = float(value)
        if math.isfinite(number):
            return number
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError(f"小米运动健康 CSV 第 {row} 条记录的数值无效")


def _parse_json_value(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text.startswith("{"):
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        if '\\"' in text:
            try:
                parsed = json.loads(text.replace('\\"', '"'))
                return parsed if isinstance(parsed, dict) else {}
            except ValueError:
                return {}
        return {}


def _csv_rows(stream: io.TextIOBase):
    try:
        for number, row in enumerate(csv.DictReader(stream), 1):
            if number > MAX_ROWS:
                raise ValueError(f"CSV 数据超过 {MAX_ROWS:,} 行上限，未导入任何数据")
            yield number, row
    except csv.Error:
        raise ValueError("小米运动健康 CSV 文件格式异常，无法解析") from None


def parse_xiaomi_fitness_stream(stream: io.TextIOBase, tz: tzinfo, bundle: NormalizedBundle) -> int:
    """Stream Xiaomi `hlth_center_fitness_data.csv` rows into `bundle`."""
    day_steps_by_day: dict[str, int] = {}
    interval_steps_by_day: dict[str, int] = defaultdict(int)
    segments: set[tuple[str, datetime, str, int]] = set()
    readings: dict[tuple[str, str], list[float]] = defaultdict(list)
    latest: dict[tuple[str, str], tuple[datetime, str]] = {}
    rows_processed = 0

    for number, row in _csv_rows(stream):
        rows_processed = number
        key = str(row.get("Key") or row.get("key") or row.get("type") or "").strip().lower()
        dt = _ts_to_local(row.get("Time") or row.get("time") or row.get("timestamp") or row.get("start_time"), tz)
        if not key or dt is None:
            continue
        day = dt.date().isoformat()
        val = _parse_json_value(str(row.get("Value") or row.get("value") or ""))

        if key in ("steps", "day_steps", "dynamic"):
            steps = val.get("steps")
            cals = val.get("calories")
            drow = bundle.daily.setdefault(day, {})
            if isinstance(steps, (int, float)) and 0 <= steps <= 300_000:
                if key == "day_steps":
                    day_steps_by_day[day] = max(day_steps_by_day.get(day, 0), int(steps))
                else:
                    start = _ts_to_local(val.get("start_time") or val.get("startTime") or row.get("start_time"), tz) or dt
                    segment = (day, start.astimezone(UTC), key, int(steps))
                    if segment not in segments:
                        segments.add(segment)
                        interval_steps_by_day[day] += int(steps)
            if isinstance(cals, (int, float)) and 0 <= cals <= 30_000:
                drow["active_energy_kcal"] = round(max(float(drow.get("active_energy_kcal") or 0.0), float(cals)), 2)

        elif key in READINGS:
            metric, field = READINGS[key]
            value = val.get(field)
            if key == "resting_heart_rate" and value is None:
                value = val.get("rhr")
            low, high = METRIC_BOUNDS[metric]
            if isinstance(value, (int, float)) and low <= value <= high:
                point = (day, metric)
                readings[point].append(float(value))
                updated = _ts_to_local(row.get("UpdateTime"), tz)
                version = (dt.astimezone(UTC), updated.astimezone(UTC).isoformat() if updated else "")
                latest[point] = max(latest.get(point, version), version)

        elif key == "sleep":
            deep_m = _csv_number(val.get("sleep_deep_duration") or val.get("deep_duration") or 0, number)
            light_m = _csv_number(val.get("sleep_light_duration") or val.get("light_duration") or 0, number)
            rem_m = _csv_number(val.get("sleep_rem_duration") or val.get("rem_duration") or 0, number)
            awake_m = _csv_number(val.get("sleep_awake_duration") or val.get("awake_duration") or 0, number)
            total_m = _csv_number(val.get("duration") or (deep_m + light_m + rem_m), number)
            if total_m <= 0:
                continue
            bed_dt = _ts_to_local(val.get("bedtime"), tz)
            wake_dt = _ts_to_local(val.get("wake_up_time"), tz)
            sleep_day = (wake_dt or dt).date().isoformat()
            total_h = round(total_m / 60.0, 2)
            awake_h = round(awake_m / 60.0, 2)
            eff = round(100.0 * total_h / (total_h + awake_h), 1) if (total_h + awake_h) > 0 else None
            key = f"simple:{sleep_day}"
            updated = _ts_to_local(row.get("UpdateTime"), tz)
            bundle.add_sleep(
                key,
                sleep_day,
                {
                    "total_sleep_hours": total_h,
                    "deep_hours": round(deep_m / 60.0, 2),
                    "core_hours": round(light_m / 60.0, 2),
                    "rem_hours": round(rem_m / 60.0, 2),
                    "awake_hours": awake_h,
                    "efficiency_pct": eff,
                    "bedtime_at": bed_dt.isoformat() if bed_dt else None,
                    "wakeup_at": wake_dt.isoformat() if wake_dt else None,
                    "record_updated_at": updated.astimezone(UTC).isoformat() if updated else None,
                },
            )

    for day in set(day_steps_by_day) | set(interval_steps_by_day):
        chosen = day_steps_by_day[day] if day in day_steps_by_day else interval_steps_by_day[day]
        bundle.daily.setdefault(day, {})["steps"] = min(300_000, chosen)
    for (day, metric), vals in readings.items():
        observed, revision = latest[(day, metric)]
        bundle.add_point(day, metric, round(sum(vals) / len(vals), 1), observed, revision or None)
        if metric == "avg_heart_rate" and (day, "resting_heart_rate") not in readings and len(vals) >= 4:
            # Estimate resting heart rate from lowest 10% readings when explicit RHR is absent.
            ordered = sorted(vals)
            tail = ordered[: max(1, len(ordered) // 10)]
            bundle.add_point(day, "resting_heart_rate", round(sum(tail) / len(tail), 1), observed, revision or None)

    return rows_processed


def parse_xiaomi_sport_stream(stream: io.TextIOBase, tz: tzinfo, bundle: NormalizedBundle) -> int:
    """Stream Xiaomi `hlth_center_sport_record.csv` rows into `bundle.workouts`."""
    count = 0
    for number, row in _csv_rows(stream):
        count = number
        dt = _ts_to_local(row.get("Time") or row.get("time"), tz)
        if dt is None:
            continue
        val = _parse_json_value(str(row.get("Value") or row.get("value") or ""))
        dur_sec = _csv_number(val.get("duration") or 0, number)
        if dur_sec < 30:
            continue
        dur_min = round(dur_sec / 60.0, 1)
        wtype = normalize_workout_type(row.get("Key") or val.get("sport_type") or "other")
        day = dt.date().isoformat()
        updated = _ts_to_local(row.get("UpdateTime"), tz)
        dist_m = val.get("distance")
        bundle.workouts.append(
            {
                "dedup_key": workout_dedup_key(day, wtype, dt, val),
                "record_updated_at": updated.astimezone(UTC).isoformat() if updated else None,
                "day": day,
                "workout_type": wtype,
                "start_at": dt.isoformat(),
                "duration_min": dur_min,
                "distance_km": round(_csv_number(dist_m, number) / 1000.0, 2) if isinstance(dist_m, (int, float)) and dist_m > 0 else None,
                "energy_kcal": round(_csv_number(val["calories"], number), 1) if isinstance(val.get("calories"), (int, float)) else None,
                "avg_hr": round(_csv_number(val["avg_hrm"], number), 1) if isinstance(val.get("avg_hrm"), (int, float)) else None,
            }
        )
    return count


def import_xiaomi_archive(
    path: Path, *, tz_name: str = "Asia/Shanghai"
) -> tuple[NormalizedBundle, dict[str, int], str]:
    """Safely stream Xiaomi CSV or ZIP archive without extracting untrusted files to disk."""
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("小米健康导出文件必须是存在的本机绝对路径普通文件")
    tz = timezone_of(tz_name)
    bundle = NormalizedBundle()
    fitness_rows = 0
    sport_rows = 0

    suffix = path.suffix.lower()
    if suffix not in (".csv", ".zip"):
        raise ValueError("仅支持小米隐私中心导出的 .csv 或 .zip 文件")
    with ExitStack() as stack:
        snapshot = stack.enter_context(path.open("rb"))
        if suffix == ".csv" and os.fstat(snapshot.fileno()).st_size > MAX_CSV_BYTES:
            raise ValueError("CSV 文件超过 128 MB 大小限制")
        digest = hashlib.file_digest(snapshot, "sha256").hexdigest()
        snapshot.seek(0)
        if suffix == ".csv":
            fh = stack.enter_context(io.TextIOWrapper(snapshot, encoding="utf-8-sig", errors="replace", newline=""))
            if SPORT_CSV in path.name.lower():
                sport_rows = parse_xiaomi_sport_stream(fh, tz, bundle)
            else:
                fitness_rows = parse_xiaomi_fitness_stream(fh, tz, bundle)
        else:
            try:
                zf = stack.enter_context(zipfile.ZipFile(snapshot, "r"))
                total_read = 0
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    base_name = Path(info.filename).name.lower()
                    if base_name not in (FITNESS_CSV, SPORT_CSV):
                        continue
                    if info.file_size > MAX_CSV_BYTES or total_read + info.file_size > MAX_CSV_BYTES * 2:
                        raise ValueError("压缩包内的健康 CSV 超过解压大小上限")
                    total_read += info.file_size
                    with zf.open(info, "r") as raw_fh:
                        text_fh = io.TextIOWrapper(raw_fh, encoding="utf-8-sig", errors="replace", newline="")
                        if base_name == FITNESS_CSV:
                            fitness_rows += parse_xiaomi_fitness_stream(text_fh, tz, bundle)
                        else:
                            sport_rows += parse_xiaomi_sport_stream(text_fh, tz, bundle)
            except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
                if isinstance(exc, RuntimeError):
                    message = str(exc).lower()
                    if "encrypted" in message or "password" in message:
                        raise ValueError("暂不支持加密的小米运动健康 ZIP 压缩包，请先解压后再导入 CSV") from None
                raise ValueError("无效或已损坏的小米运动健康 ZIP 压缩包") from None
        # A path can be replaced, or its contents changed in place while retaining size and mtime.
        snapshot.seek(0)
        if hashlib.file_digest(snapshot, "sha256").hexdigest() != digest:
            raise ValueError("小米健康导出文件在读取期间发生变化，请重新导入")

    return bundle, {"fitness_rows": fitness_rows, "sport_rows": sport_rows}, digest
