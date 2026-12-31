"""30-day Z-score recovery analysis, 7-day sleep stages, and ACWR training load analytics."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta
from statistics import mean, stdev
from typing import Any

from .adapters import InputError, timezone_of
from .db import HealthStore


def _today(tz_name: str) -> date:
    return datetime.now(timezone_of(tz_name)).date()


def _date_range(
    start_date: str | None, end_date: str | None, tz_name: str, *, lookback_days: int
) -> tuple[date, date]:
    try:
        end = date.fromisoformat(end_date) if end_date else _today(tz_name)
        start = date.fromisoformat(start_date) if start_date else end - timedelta(days=lookback_days)
    except (TypeError, ValueError, OverflowError) as exc:
        raise InputError("日期无效，请使用有效的 YYYY-MM-DD 日期") from exc
    return start, end


def _zscore(value: float | None, history: list[float]) -> float | None:
    if value is None or len(history) < 3:
        return None
    mu = mean(history)
    sigma = stdev(history)
    if sigma < 1e-6:
        return 0.0
    return round((value - mu) / sigma, 2)


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def summary(
    store: HealthStore,
    *,
    tz_name: str = "Asia/Shanghai",
    start_date: str | None = None,
    end_date: str | None = None,
    days: int = 7,
) -> dict[str, Any]:
    start, end = _date_range(start_date, end_date, tz_name, lookback_days=max(1, days) - 1)
    with closing(store.connect()) as db:
        metrics = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM daily_metrics WHERE day BETWEEN ? AND ? ORDER BY day ASC",
                (start.isoformat(), end.isoformat()),
            )
        ]
        sleeps = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM sleep_sessions WHERE sleep_day BETWEEN ? AND ? ORDER BY sleep_day ASC",
                (start.isoformat(), end.isoformat()),
            )
        ]
        workouts = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM workouts WHERE day BETWEEN ? AND ? ORDER BY start_at DESC",
                (start.isoformat(), end.isoformat()),
            )
        ]
    steps_vals = [r["steps"] for r in metrics if r.get("steps") is not None]
    rhr_vals = [r["resting_heart_rate"] for r in metrics if r.get("resting_heart_rate") is not None]
    spo2_vals = [r["spo2_pct"] for r in metrics if r.get("spo2_pct") is not None]
    sleep_vals = [r["total_sleep_hours"] for r in sleeps if r.get("total_sleep_hours") is not None]

    return {
        "ok": True,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "daily_metrics": metrics,
        "sleep_sessions": sleeps,
        "workout_count": len(workouts),
        "averages": {
            "steps": round(mean(steps_vals)) if steps_vals else None,
            "resting_heart_rate": round(mean(rhr_vals), 1) if rhr_vals else None,
            "spo2_pct": round(mean(spo2_vals), 1) if spo2_vals else None,
            "sleep_hours": round(mean(sleep_vals), 2) if sleep_vals else None,
        },
        "latest_day": metrics[-1]["day"] if metrics else (sleeps[-1]["sleep_day"] if sleeps else None),
    }


def list_workouts(
    store: HealthStore,
    *,
    tz_name: str = "Asia/Shanghai",
    start_date: str | None = None,
    end_date: str | None = None,
    workout_type: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    start, end = _date_range(start_date, end_date, tz_name, lookback_days=30)
    sql = "SELECT * FROM workouts WHERE day BETWEEN ? AND ?"
    params: list[Any] = [start.isoformat(), end.isoformat()]
    if workout_type:
        sql += " AND workout_type=?"
        params.append(workout_type)
    sql += " ORDER BY start_at DESC LIMIT ?"
    params.append(max(1, min(100, limit)))
    with closing(store.connect()) as db:
        rows = [dict(r) for r in db.execute(sql, params)]
    return {"ok": True, "start_date": start.isoformat(), "end_date": end.isoformat(), "workouts": rows}


def acwr(store: HealthStore, *, ref_day: date) -> dict[str, Any]:
    """Compute Acute (7d) : Chronic (28d weekly avg) Workout Load Ratio."""
    start_28 = (ref_day - timedelta(days=27)).isoformat()
    start_7 = (ref_day - timedelta(days=6)).isoformat()
    end = ref_day.isoformat()
    with closing(store.connect()) as db:
        rows = db.execute(
            "SELECT day, duration_min, energy_kcal FROM workouts WHERE day BETWEEN ? AND ?",
            (start_28, end),
        ).fetchall()

    def load_of(r) -> float:
        dur = float(r["duration_min"] or 0.0)
        kcal = float(r["energy_kcal"] or 0.0)
        return dur + (kcal / 20.0)

    acute = sum(load_of(r) for r in rows if r["day"] >= start_7)
    chronic_total = sum(load_of(r) for r in rows)
    chronic_weekly = chronic_total / 4.0
    if chronic_weekly < 1e-3:
        ratio = None
        band = "insufficient_data"
    else:
        ratio = round(acute / chronic_weekly, 2)
        if ratio < 0.8:
            band = "detraining"
        elif ratio <= 1.3:
            band = "sweet_spot"
        elif ratio <= 1.5:
            band = "caution"
        else:
            band = "overload_risk"
    return {
        "acute_7d_load": round(acute, 1),
        "chronic_weekly_load": round(chronic_weekly, 1),
        "acwr": ratio,
        "band": band,
    }


def recovery(
    store: HealthStore,
    *,
    tz_name: str = "Asia/Shanghai",
    days: int = 7,
    end_date: str | None = None,
) -> dict[str, Any]:
    baseline, ref = _date_range(None, end_date, tz_name, lookback_days=30)
    baseline_start = baseline.isoformat()
    recent_start = (ref - timedelta(days=max(1, days) - 1)).isoformat()

    with closing(store.connect()) as db:
        all_metrics = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM daily_metrics WHERE day BETWEEN ? AND ? ORDER BY day ASC",
                (baseline_start, ref.isoformat()),
            )
        ]
        all_sleeps = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM sleep_sessions WHERE sleep_day BETWEEN ? AND ? ORDER BY sleep_day ASC",
                (baseline_start, ref.isoformat()),
            )
        ]

    latest_metric = all_metrics[-1] if all_metrics else {}
    latest_sleep = all_sleeps[-1] if all_sleeps else {}

    sleep_hist = [float(r["total_sleep_hours"]) for r in all_sleeps if r.get("total_sleep_hours") is not None]
    rhr_hist = [float(r["resting_heart_rate"]) for r in all_metrics if r.get("resting_heart_rate") is not None]
    hrv_hist = [float(r["hrv_ms"]) for r in all_metrics if r.get("hrv_ms") is not None]
    spo2_hist = [float(r["spo2_pct"]) for r in all_metrics if r.get("spo2_pct") is not None]

    z_sleep = _zscore(latest_sleep.get("total_sleep_hours"), sleep_hist)
    z_rhr = _zscore(latest_metric.get("resting_heart_rate"), rhr_hist)
    z_hrv = _zscore(latest_metric.get("hrv_ms"), hrv_hist)
    z_spo2 = _zscore(latest_metric.get("spo2_pct"), spo2_hist)

    components: list[tuple[float, float]] = []
    if latest_sleep.get("total_sleep_hours") is not None:
        # Target 7.5h sleep + Z-score adjustment
        hrs = float(latest_sleep["total_sleep_hours"])
        sleep_component = _clamp(75.0 + (hrs - 7.5) * 14.0 + ((z_sleep or 0.0) * 6.0), 15.0, 100.0)
        components.append((0.45, sleep_component))
    if z_rhr is not None:
        # Lower resting HR than baseline = better recovery (inverted Z-score)
        components.append((0.25, _clamp(75.0 - z_rhr * 12.0, 10.0, 100.0)))
    if z_hrv is not None:
        components.append((0.20, _clamp(75.0 + z_hrv * 12.0, 10.0, 100.0)))
    if latest_metric.get("spo2_pct") is not None:
        spo2 = float(latest_metric["spo2_pct"])
        components.append((0.10, _clamp(100.0 - max(0.0, 97.0 - spo2) * 15.0, 20.0, 100.0)))

    if not components:
        score = None
        band = "insufficient_data"
    else:
        total_w = sum(w for w, _ in components)
        score = round(sum(w * v for w, v in components) / total_w)
        band = "green" if score >= 75 else "yellow" if score >= 55 else "red"

    alerts: list[str] = []
    if latest_sleep.get("total_sleep_hours") is not None and float(latest_sleep["total_sleep_hours"]) < 6.0:
        alerts.append(f"最近一晚睡眠仅 {latest_sleep['total_sleep_hours']:.1f} 小时，建议今晚提前入睡。")
    if z_rhr is not None and z_rhr >= 1.5:
        alerts.append("静息心率显著高于 30 日基线，注意疲劳或压力信号。")
    if latest_metric.get("spo2_pct") is not None and float(latest_metric["spo2_pct"]) < 95.0:
        alerts.append(f"血氧偏低（{latest_metric['spo2_pct']:.1f}%），建议留意呼吸与睡眠质量。")

    load = acwr(store, ref_day=ref)
    if load["band"] == "overload_risk":
        alerts.append(f"训练负荷偏高（ACWR {load['acwr']}），建议安排恢复日。")

    recent_sleep = [r for r in all_sleeps if r["sleep_day"] >= recent_start]
    recent_metrics = [r for r in all_metrics if r["day"] >= recent_start]
    return {
        "ok": True,
        "as_of": latest_sleep.get("sleep_day") or latest_metric.get("day") or ref.isoformat(),
        "recovery_score": score,
        "band": band,
        "z_scores": {"sleep": z_sleep, "rhr": z_rhr, "hrv": z_hrv, "spo2": z_spo2},
        "baseline_30d": {
            "sleep_hours": round(mean(sleep_hist), 2) if sleep_hist else None,
            "resting_heart_rate": round(mean(rhr_hist), 1) if rhr_hist else None,
            "hrv_ms": round(mean(hrv_hist), 1) if hrv_hist else None,
            "spo2_pct": round(mean(spo2_hist), 1) if spo2_hist else None,
        },
        "latest_sleep": latest_sleep,
        "latest_metric": latest_metric,
        "recent_sleep": recent_sleep,
        "recent_metrics": recent_metrics,
        "acwr": load,
        "alerts": alerts,
    }


def trends(store: HealthStore, *, tz_name: str = "Asia/Shanghai", weeks: int = 4) -> dict[str, Any]:
    ref = _today(tz_name)
    weeks = max(1, min(16, weeks))
    buckets: list[dict[str, Any]] = []
    with closing(store.connect()) as db:
        for idx in range(weeks):
            w_end = ref - timedelta(days=idx * 7)
            w_start = w_end - timedelta(days=6)
            rows = db.execute(
                "SELECT duration_min, distance_km, energy_kcal FROM workouts WHERE day BETWEEN ? AND ?",
                (w_start.isoformat(), w_end.isoformat()),
            ).fetchall()
            buckets.append(
                {
                    "start_date": w_start.isoformat(),
                    "end_date": w_end.isoformat(),
                    "workouts": len(rows),
                    "duration_min": round(sum(float(r["duration_min"] or 0) for r in rows), 1),
                    "distance_km": round(sum(float(r["distance_km"] or 0) for r in rows), 2),
                    "energy_kcal": round(sum(float(r["energy_kcal"] or 0) for r in rows), 1),
                }
            )
    buckets.reverse()
    return {
        "ok": True,
        "weeks": buckets,
        "acwr": acwr(store, ref_day=ref),
        "has_data": any(b["workouts"] > 0 for b in buckets),
    }
