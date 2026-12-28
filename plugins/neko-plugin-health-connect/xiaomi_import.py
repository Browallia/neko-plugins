"""Streaming parser for Xiaomi Privacy Center (`account.xiaomi.com`) CSV and ZIP exports."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .adapters import (
    NormalizedBundle,
    normalize_workout_type,
    timezone_of,
    workout_dedup_key,
)

MAX_CSV_BYTES = 128 * 1024 * 1024
MAX_ROWS = 500_000
FITNESS_CSV = "hlth_center_fitness_data.csv"
SPORT_CSV = "hlth_center_sport_record.csv"


def _ts_to_local(ts_raw: Any, tz: ZoneInfo) -> datetime | None:
    try:
        val = float(ts_raw)
    except (TypeError, ValueError):
        return None
    if val > 1e12:
        val /= 1000.0
    if val < 946_684_800 or val > 4_102_444_800:
        return None
    return datetime.fromtimestamp(val, tz)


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


def parse_xiaomi_fitness_stream(stream: io.TextIOBase, tz: ZoneInfo, bundle: NormalizedBundle) -> int:
    """Stream Xiaomi `hlth_center_fitness_data.csv` rows into `bundle`."""
    reader = csv.DictReader(stream)
    hr_by_day: dict[str, list[float]] = defaultdict(list)
    rhr_by_day: dict[str, list[float]] = defaultdict(list)
    spo2_by_day: dict[str, list[float]] = defaultdict(list)
    rows_processed = 0

    for row in reader:
        rows_processed += 1
        if rows_processed > MAX_ROWS:
            break
        key = str(row.get("Key") or row.get("key") or "").strip().lower()
        dt = _ts_to_local(row.get("Time") or row.get("time"), tz)
        if not key or dt is None:
            continue
        day = dt.date().isoformat()
        val = _parse_json_value(str(row.get("Value") or row.get("value") or ""))

        if key in ("steps", "day_steps", "dynamic"):
            steps = val.get("steps")
            cals = val.get("calories")
            drow = bundle.daily.setdefault(day, {})
            if isinstance(steps, (int, float)) and 0 <= steps <= 300_000:
                prev = drow.get("steps") or 0
                drow["steps"] = max(int(prev), int(steps)) if key == "day_steps" else int(prev) + int(steps)
            if isinstance(cals, (int, float)) and 0 <= cals <= 30_000:
                drow["active_energy_kcal"] = round(max(float(drow.get("active_energy_kcal") or 0.0), float(cals)), 2)

        elif key in ("heart_rate", "single_heart_rate"):
            bpm = val.get("bpm")
            if isinstance(bpm, (int, float)) and 25 <= bpm <= 240:
                hr_by_day[day].append(float(bpm))

        elif key == "resting_heart_rate":
            bpm = val.get("bpm") or val.get("rhr")
            if isinstance(bpm, (int, float)) and 25 <= bpm <= 220:
                rhr_by_day[day].append(float(bpm))

        elif key in ("spo2", "single_spo2"):
            spo2 = val.get("spo2")
            if isinstance(spo2, (int, float)) and 50 <= spo2 <= 100:
                spo2_by_day[day].append(float(spo2))

        elif key == "sleep":
            deep_m = float(val.get("sleep_deep_duration") or val.get("deep_duration") or 0)
            light_m = float(val.get("sleep_light_duration") or val.get("light_duration") or 0)
            rem_m = float(val.get("sleep_rem_duration") or val.get("rem_duration") or 0)
            awake_m = float(val.get("sleep_awake_duration") or val.get("awake_duration") or 0)
            total_m = float(val.get("duration") or (deep_m + light_m + rem_m))
            if total_m <= 0:
                continue
            bed_dt = _ts_to_local(val.get("bedtime"), tz)
            wake_dt = _ts_to_local(val.get("wake_up_time"), tz)
            sleep_day = (wake_dt or dt).date().isoformat()
            total_h = round(total_m / 60.0, 2)
            awake_h = round(awake_m / 60.0, 2)
            eff = round(100.0 * total_h / (total_h + awake_h), 1) if (total_h + awake_h) > 0 else None
            prev_sleep = bundle.sleep.get(sleep_day)
            if prev_sleep is None or total_h >= float(prev_sleep.get("total_sleep_hours") or 0):
                bundle.sleep[sleep_day] = {
                    "total_sleep_hours": total_h,
                    "deep_hours": round(deep_m / 60.0, 2),
                    "core_hours": round(light_m / 60.0, 2),
                    "rem_hours": round(rem_m / 60.0, 2),
                    "awake_hours": awake_h,
                    "efficiency_pct": eff,
                    "bedtime_at": bed_dt.isoformat() if bed_dt else None,
                    "wakeup_at": wake_dt.isoformat() if wake_dt else None,
                }

    for day, vals in hr_by_day.items():
        drow = bundle.daily.setdefault(day, {})
        drow["avg_heart_rate"] = round(sum(vals) / len(vals), 1)
        if day not in rhr_by_day and len(vals) >= 4:
            # Estimate resting heart rate from lowest 10% readings when explicit RHR is absent.
            ordered = sorted(vals)
            tail = ordered[: max(1, len(ordered) // 10)]
            drow.setdefault("resting_heart_rate", round(sum(tail) / len(tail), 1))
    for day, vals in rhr_by_day.items():
        bundle.daily.setdefault(day, {})["resting_heart_rate"] = round(sum(vals) / len(vals), 1)
    for day, vals in spo2_by_day.items():
        bundle.daily.setdefault(day, {})["spo2_pct"] = round(sum(vals) / len(vals), 1)

    return rows_processed


def parse_xiaomi_sport_stream(stream: io.TextIOBase, tz: ZoneInfo, bundle: NormalizedBundle) -> int:
    """Stream Xiaomi `hlth_center_sport_record.csv` rows into `bundle.workouts`."""
    reader = csv.DictReader(stream)
    count = 0
    for row in reader:
        count += 1
        if count > MAX_ROWS:
            break
        dt = _ts_to_local(row.get("Time") or row.get("time"), tz)
        if dt is None:
            continue
        val = _parse_json_value(str(row.get("Value") or row.get("value") or ""))
        dur_sec = float(val.get("duration") or 0)
        if dur_sec < 30:
            continue
        dur_min = round(dur_sec / 60.0, 1)
        wtype = normalize_workout_type(row.get("Key") or val.get("sport_type") or "other")
        day = dt.date().isoformat()
        start_at = dt.isoformat()
        dist_m = val.get("distance")
        bundle.workouts.append(
            {
                "dedup_key": workout_dedup_key(day, wtype, start_at, dur_min),
                "day": day,
                "workout_type": wtype,
                "start_at": start_at,
                "duration_min": dur_min,
                "distance_km": round(float(dist_m) / 1000.0, 2) if isinstance(dist_m, (int, float)) and dist_m > 0 else None,
                "energy_kcal": round(float(val["calories"]), 1) if isinstance(val.get("calories"), (int, float)) else None,
                "avg_hr": round(float(val["avg_hrm"]), 1) if isinstance(val.get("avg_hrm"), (int, float)) else None,
            }
        )
    return count


def import_xiaomi_archive(path: Path, *, tz_name: str = "Asia/Shanghai") -> tuple[NormalizedBundle, dict[str, int]]:
    """Safely stream Xiaomi CSV or ZIP archive without extracting untrusted files to disk."""
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("小米健康导出文件必须是存在的本机绝对路径普通文件")
    tz = timezone_of(tz_name)
    bundle = NormalizedBundle()
    fitness_rows = 0
    sport_rows = 0

    suffix = path.suffix.lower()
    if suffix == ".csv":
        if path.stat().st_size > MAX_CSV_BYTES:
            raise ValueError("CSV 文件超过 128 MB 大小限制")
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            if SPORT_CSV in path.name.lower():
                sport_rows = parse_xiaomi_sport_stream(fh, tz, bundle)
            else:
                fitness_rows = parse_xiaomi_fitness_stream(fh, tz, bundle)
    elif suffix == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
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
    else:
        raise ValueError("仅支持小米隐私中心导出的 .csv 或 .zip 文件")

    return bundle, {"fitness_rows": fitness_rows, "sport_rows": sport_rows}
