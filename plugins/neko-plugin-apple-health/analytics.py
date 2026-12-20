"""Read-only health reports, period comparisons and deterministic analytics."""

import math
from datetime import datetime, timedelta
from statistics import mean, stdev

from .adapters import CUMULATIVE, METRICS, InputError, day_of, workout_kind
from .db import rows

ONE_DAY = timedelta(days=1)
SLEEP_FIELDS = (
    "total_sleep_hours",
    "deep_hours",
    "core_hours",
    "rem_hours",
    "awake_hours",
)
WORKOUT_FIELDS = (
    "workout_day",
    "workout_type",
    "start_at",
    "end_at",
    "duration_sec",
    "distance_km",
    "active_energy_kcal",
    "avg_pace_sec_per_km",
    "avg_heart_rate",
    "max_heart_rate",
    "source",
)
WORKOUT_MET_WEIGHTS = {
    "hiit": 1.6,
    "running": 1.4,
    "swimming": 1.35,
    "cycling": 1.2,
    "hiking": 1.15,
    "strength": 1.1,
    "walking": 0.7,
    "yoga": 0.6,
    "other": 1.0,
}
DEFAULT_SLEEP_TARGET_HOURS = 7.5
READINESS_WEIGHTS = {
    "sleep": 0.35,
    "ln_hrv": 0.30,
    "resting_heart_rate": 0.20,
    "training_load": 0.15,
}
TRIMP_HIGH_DAILY_REF = 120.0


def range_of(args, today, default):
    end = day_of(args["end_date"]) if "end_date" in args else today
    days = args.get("days", default)
    if type(days) is not int or not 1 <= days <= 90:
        raise InputError("days 须为 1–90")
    start = (
        day_of(args["start_date"])
        if "start_date" in args
        else end - (days - 1) * ONE_DAY
    )
    if not 0 <= (end - start).days < 90:
        raise InputError("查询日期须正序且跨度不超过 90 天")
    return start, end


def series(connection, start, end):
    metric_columns = ", ".join(f"d.{field}" for field in METRICS)
    sleep_columns = ", ".join(f"s.{field}" for field in SLEEP_FIELDS)
    return rows(
        connection.execute(
            f"""WITH days(day) AS (
                SELECT day FROM daily_metrics WHERE day BETWEEN ? AND ?
                UNION SELECT sleep_day FROM sleep_sessions WHERE sleep_day BETWEEN ? AND ?
            )
            SELECT days.day,{metric_columns},{sleep_columns}
            FROM days LEFT JOIN daily_metrics d ON d.day=days.day
            LEFT JOIN sleep_sessions s ON s.sleep_day=days.day ORDER BY days.day""",
            (start.isoformat(), end.isoformat()) * 2,
        )
    )


def sleep_series(connection, start, end):
    return rows(
        connection.execute(
            """SELECT sleep_day, bedtime_at, wakeup_at, in_bed_hours,
                      total_sleep_hours, deep_hours, core_hours, rem_hours,
                      awake_hours, efficiency_pct
               FROM sleep_sessions
               WHERE sleep_day BETWEEN ? AND ?
               ORDER BY sleep_day""",
            (start.isoformat(), end.isoformat()),
        )
    )


def workout_series(connection, start, end, where="", params=()):
    return rows(
        connection.execute(
            f"""SELECT workout_day, workout_type, duration_sec, avg_heart_rate,
                       max_heart_rate, active_energy_kcal, distance_km
                FROM workouts
                WHERE workout_day BETWEEN ? AND ?{where}
                ORDER BY workout_day, start_at""",
            (start.isoformat(), end.isoformat(), *params),
        )
    )


def means(data):
    result = {}
    for key in (*METRICS, *SLEEP_FIELDS):
        values = [row[key] for row in data if row[key] is not None]
        if values:
            result[key] = round(mean(values), 3)
    return result


def clamp(value, low=0.0, high=100.0):
    return max(low, min(high, value))


def _z_level(z_score):
    magnitude = abs(z_score)
    if magnitude >= 2.5:
        return "extreme"
    if magnitude >= 2.0:
        return "alert"
    if magnitude >= 1.5:
        return "significant"
    if magnitude >= 1.0:
        return "watch"
    return "normal"


def _compute_baseline_metric(values, current, *, transform=None):
    valid = [
        (transform(v) if transform else v)
        for v in values
        if v is not None and (transform is None or v > 0)
    ]
    if current is None or (transform is not None and current <= 0):
        return None
    current_t = transform(current) if transform is not None else current
    if current_t is None or len(valid) < 2:
        return None
    mu = mean(valid)
    sigma = stdev(valid)
    if sigma < 1e-6:
        z_score = 0.0
    else:
        z_score = (current_t - mu) / sigma
    return {
        "current": round(current, 3),
        "current_transformed": round(current_t, 4) if transform else round(current, 3),
        "baseline_mean": round(mu, 4 if transform else 3),
        "baseline_std": round(sigma, 4 if transform else 3),
        "z_score": round(z_score, 2),
        "level": _z_level(z_score),
        "sample_days": len(valid),
    }


def rolling_baseline_zscores(connection, ref_day):
    """30-day rolling baseline Z-scores for ln(HRV), RHR, respiratory_rate.

    Falls back to 7-day baseline (confidence='low') if fewer than 14 days of
    baseline samples exist in the 30-day window.
    """
    all_rows = series(connection, ref_day - 36 * ONE_DAY, ref_day)
    recent_cutoff = (ref_day - 6 * ONE_DAY).isoformat()
    recent = [r for r in all_rows if r["day"] >= recent_cutoff]

    def latest_value(rows_list, key):
        for row in reversed(rows_list):
            if row.get(key) is not None:
                return row[key], row["day"]
        return None, None

    specs = (
        ("ln_hrv", "hrv_ms", math.log),
        ("resting_heart_rate", "resting_heart_rate", None),
        ("respiratory_rate", "respiratory_rate", None),
    )
    metrics_out = {}
    missing = []
    confidences = []

    for out_key, col, transform in specs:
        current, current_day = latest_value(recent, col)
        if current is None or (transform is not None and current <= 0):
            missing.append(out_key)
            continue
        cur_date = day_of(current_day)
        start_30 = (cur_date - 30 * ONE_DAY).isoformat()
        start_7 = (cur_date - 7 * ONE_DAY).isoformat()
        vals_30 = [
            r[col]
            for r in all_rows
            if start_30 <= r["day"] < current_day and r.get(col) is not None
        ]
        vals_7 = [
            r[col]
            for r in all_rows
            if start_7 <= r["day"] < current_day and r.get(col) is not None
        ]
        if len(vals_30) >= 14:
            stats = _compute_baseline_metric(vals_30, current, transform=transform)
            window_days = 30
            confidence = "high" if len(vals_30) >= 21 else "medium"
        elif len(vals_7) >= 3:
            stats = _compute_baseline_metric(vals_7, current, transform=transform)
            window_days = 7
            confidence = "low"
        elif len(vals_30) >= 3:
            stats = _compute_baseline_metric(vals_30, current, transform=transform)
            window_days = 30
            confidence = "low"
        else:
            missing.append(out_key)
            continue
        if stats is None:
            missing.append(out_key)
            continue
        stats["as_of"] = current_day
        stats["baseline_window_days"] = window_days
        stats["confidence"] = confidence
        metrics_out[out_key] = stats
        confidences.append(confidence)

    if not metrics_out:
        overall_confidence = "none"
    elif "low" in confidences or len(metrics_out) < 2:
        overall_confidence = "low"
    elif all(c == "high" for c in confidences) and len(metrics_out) == 3:
        overall_confidence = "high"
    else:
        overall_confidence = "medium"

    return {
        "window_days": 30
        if any(m["baseline_window_days"] == 30 for m in metrics_out.values())
        else (7 if metrics_out else 0),
        "confidence": overall_confidence,
        "missing_factors": missing,
        "metrics": metrics_out,
    }


def session_trimp(workout_row, resting_hr=None):
    """Simplified Banister/Edwards TRIMP with MET fallback when HR is missing."""
    duration_min = (workout_row.get("duration_sec") or 0) / 60.0
    if duration_min <= 0:
        return 0.0
    avg_hr = workout_row.get("avg_heart_rate")
    if avg_hr is not None and avg_hr > 0:
        rhr = resting_hr if (resting_hr and 30 <= resting_hr <= 110) else 60.0
        max_hr = workout_row.get("max_heart_rate")
        hr_max_est = max(max_hr or 0, avg_hr + 15, 190.0)
        denom = max(hr_max_est - rhr, 40.0)
        hr_ratio = max(0.0, min(1.2, (avg_hr - rhr) / denom))
        # Banister-style exponential intensity factor scaled to ~0.64..3.5
        intensity_factor = 0.64 * math.exp(1.92 * hr_ratio)
        return duration_min * intensity_factor
    kind = workout_row.get("workout_type") or "other"
    met_weight = WORKOUT_MET_WEIGHTS.get(kind, 1.0)
    return duration_min * met_weight


def training_load_acwr(connection, end_day, where="", params=()):
    """Compute simplified TRIMP and 7d/28d EWMA ACWR.

    Degrades gracefully to 7-day total duration & intensity breakdown when
    workout history span is shorter than 21 days.
    """
    lookback_start = end_day - 41 * ONE_DAY
    workouts = workout_series(connection, lookback_start, end_day, where, params)
    rhr_row = connection.execute(
        """SELECT AVG(resting_heart_rate) FROM daily_metrics
           WHERE day BETWEEN ? AND ? AND resting_heart_rate IS NOT NULL""",
        ((end_day - 29 * ONE_DAY).isoformat(), end_day.isoformat()),
    ).fetchone()
    baseline_rhr = rhr_row[0] if rhr_row and rhr_row[0] is not None else None

    daily_trimp = {}
    daily_duration_min = {}
    first_workout_day = None
    for item in workouts:
        wday = item["workout_day"]
        if first_workout_day is None or wday < first_workout_day:
            first_workout_day = wday
        daily_trimp[wday] = daily_trimp.get(wday, 0.0) + session_trimp(
            item, baseline_rhr
        )
        daily_duration_min[wday] = daily_duration_min.get(wday, 0.0) + (
            (item.get("duration_sec") or 0) / 60.0
        )

    # Also check global earliest workout day in DB to evaluate history coverage
    earliest_row = connection.execute(
        f"SELECT MIN(workout_day) FROM workouts WHERE workout_day <= ?{where}",
        (end_day.isoformat(), *params),
    ).fetchone()
    earliest_any = earliest_row[0] if earliest_row else None
    history_span_days = (
        (end_day - day_of(earliest_any)).days + 1 if earliest_any else 0
    )

    last_7_start = (end_day - 6 * ONE_DAY).isoformat()
    last_7_workouts = [w for w in workouts if w["workout_day"] >= last_7_start]
    total_duration_7d_min = round(
        sum((w.get("duration_sec") or 0) / 60.0 for w in last_7_workouts), 1
    )
    high_intensity_7d_min = round(
        sum(
            (w.get("duration_sec") or 0) / 60.0
            for w in last_7_workouts
            if w["workout_type"] == "hiit" or (w.get("avg_heart_rate") or 0) >= 150
        ),
        1,
    )
    trimp_7d = round(
        sum(v for d, v in daily_trimp.items() if d >= last_7_start),
        2,
    )
    yesterday_key = (end_day - ONE_DAY).isoformat()
    today_key = end_day.isoformat()
    yesterday_trimp = round(daily_trimp.get(yesterday_key, 0.0), 2)
    today_trimp = round(daily_trimp.get(today_key, 0.0), 2)

    missing_factors = []
    if not workouts:
        missing_factors.append("workouts")
    elif history_span_days < 21:
        missing_factors.append("workout_history_21d")

    if history_span_days < 21 or not workouts:
        return {
            "mode": "duration_7d_fallback",
            "confidence": "low" if workouts else "none",
            "missing_factors": missing_factors,
            "history_span_days": history_span_days,
            "workouts_7d": len(last_7_workouts),
            "duration_7d_min": total_duration_7d_min,
            "high_intensity_7d_min": high_intensity_7d_min,
            "high_intensity_ratio_pct": round(
                100.0 * high_intensity_7d_min / total_duration_7d_min, 1
            )
            if total_duration_7d_min > 0
            else 0.0,
            "trimp_7d": trimp_7d,
            "yesterday_trimp": yesterday_trimp,
            "today_trimp": today_trimp,
            "acute_load_ewma_7d": None,
            "chronic_load_ewma_28d": None,
            "acwr": None,
            "zone": "insufficient_history",
        }

    # Standard EWMA ACWR (Williams et al. 2017): lambda = 2 / (N + 1)
    alpha_acute = 2.0 / (7.0 + 1.0)
    alpha_chronic = 2.0 / (28.0 + 1.0)
    ewma_acute = None
    ewma_chronic = None
    for offset in range(41, -1, -1):
        d = (end_day - offset * ONE_DAY).isoformat()
        load = daily_trimp.get(d, 0.0)
        if ewma_acute is None:
            ewma_acute = load
            ewma_chronic = load
        else:
            ewma_acute = load * alpha_acute + (1.0 - alpha_acute) * ewma_acute
            ewma_chronic = load * alpha_chronic + (1.0 - alpha_chronic) * ewma_chronic

    acwr = round(ewma_acute / ewma_chronic, 2) if ewma_chronic and ewma_chronic > 0.5 else None
    if acwr is None:
        zone = "low_chronic_base"
    elif acwr < 0.8:
        zone = "detraining"
    elif acwr <= 1.3:
        zone = "sweet_spot"
    elif acwr <= 1.5:
        zone = "caution"
    else:
        zone = "overload_risk"

    confidence = "high" if history_span_days >= 28 else "medium"
    return {
        "mode": "ewma_acwr",
        "confidence": confidence,
        "missing_factors": missing_factors,
        "history_span_days": history_span_days,
        "workouts_7d": len(last_7_workouts),
        "duration_7d_min": total_duration_7d_min,
        "high_intensity_7d_min": high_intensity_7d_min,
        "high_intensity_ratio_pct": round(
            100.0 * high_intensity_7d_min / total_duration_7d_min, 1
        )
        if total_duration_7d_min > 0
        else 0.0,
        "trimp_7d": trimp_7d,
        "yesterday_trimp": yesterday_trimp,
        "today_trimp": today_trimp,
        "acute_load_ewma_7d": round(ewma_acute, 2),
        "chronic_load_ewma_28d": round(ewma_chronic, 2),
        "acwr": acwr,
        "zone": zone,
    }


def sleep_debt_and_consistency(connection, end_day):
    """7-day cumulative sleep debt & bedtime consistency (stdev in minutes)."""
    goal_row = connection.execute(
        """SELECT target_value FROM fitness_goals
           WHERE goal_key='daily_sleep_hours' AND enabled=1"""
    ).fetchone()
    target_hours = (
        float(goal_row[0])
        if goal_row and goal_row[0] and float(goal_row[0]) > 0
        else DEFAULT_SLEEP_TARGET_HOURS
    )
    sessions = sleep_series(connection, end_day - 6 * ONE_DAY, end_day)
    missing = []
    if not sessions:
        return {
            "window_days": 7,
            "nights_recorded": 0,
            "target_sleep_hours": round(target_hours, 2),
            "sleep_debt_7d_hours": None,
            "avg_sleep_hours_7d": None,
            "avg_efficiency_pct_7d": None,
            "bedtime_variability_min": None,
            "confidence": "none",
            "missing_factors": ["sleep_sessions"],
        }

    debt = sum(max(0.0, target_hours - row["total_sleep_hours"]) for row in sessions)
    avg_sleep = mean(row["total_sleep_hours"] for row in sessions)
    efficiencies = [
        row["efficiency_pct"] for row in sessions if row.get("efficiency_pct") is not None
    ]
    avg_eff = round(mean(efficiencies), 2) if efficiencies else None
    if not efficiencies:
        missing.append("sleep_efficiency")

    # Convert bedtime timestamps to minutes relative to midnight (-720..+720)
    # so 23:30 (-30) and 00:30 (+30) have stdev ~42 min instead of ~1380 min.
    bedtime_offsets = []
    for row in sessions:
        raw = row.get("bedtime_at")
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            continue
        minutes = dt.hour * 60 + dt.minute + dt.second / 60.0
        # Center around midnight: 18:00..23:59 -> -360..-1; 00:00..17:59 -> 0..1079
        if minutes >= 12 * 60:
            minutes -= 24 * 60
        bedtime_offsets.append(minutes)

    if len(bedtime_offsets) >= 2:
        bedtime_std_min = round(stdev(bedtime_offsets), 1)
    else:
        bedtime_std_min = None
        missing.append("bedtime_at_samples")

    nights = len(sessions)
    confidence = "high" if nights >= 6 else ("medium" if nights >= 4 else "low")
    if bedtime_std_min is None and confidence == "high":
        confidence = "medium"

    return {
        "window_days": 7,
        "nights_recorded": nights,
        "target_sleep_hours": round(target_hours, 2),
        "sleep_debt_7d_hours": round(debt, 2),
        "avg_sleep_hours_7d": round(avg_sleep, 2),
        "avg_efficiency_pct_7d": avg_eff,
        "bedtime_variability_min": bedtime_std_min,
        "confidence": confidence,
        "missing_factors": missing,
    }


def early_anomaly_warnings(connection, end_day):
    """3-signal early anomaly warning across RHR, ln(HRV), respiratory_rate, SpO2.

    Flags a warning when >=2 signals deviate consecutively for >=2 days relative
    to the 30-day rolling baseline (or 7-day fallback with low confidence).
    """
    all_rows = series(connection, end_day - 34 * ONE_DAY, end_day)
    recent_cutoff = (end_day - 2 * ONE_DAY).isoformat()
    recent_3 = [r for r in all_rows if r["day"] >= recent_cutoff]

    def baseline_stats(col, before_day, transform=None):
        before_date = day_of(before_day)
        start_30 = (before_date - 30 * ONE_DAY).isoformat()
        start_7 = (before_date - 7 * ONE_DAY).isoformat()
        vals30 = [
            transform(r[col]) if transform else r[col]
            for r in all_rows
            if start_30 <= r["day"] < before_day
            and r.get(col) is not None
            and (transform is None or r[col] > 0)
        ]
        vals7 = [
            transform(r[col]) if transform else r[col]
            for r in all_rows
            if start_7 <= r["day"] < before_day
            and r.get(col) is not None
            and (transform is None or r[col] > 0)
        ]
        if len(vals30) >= 14:
            return (
                mean(vals30),
                stdev(vals30),
                30,
                "high" if len(vals30) >= 21 else "medium",
            )
        if len(vals7) >= 3:
            return mean(vals7), stdev(vals7), 7, "low"
        if len(vals30) >= 3:
            return mean(vals30), stdev(vals30), 30, "low"
        return None

    checks = (
        ("resting_heart_rate", "resting_heart_rate", None, 1.5, "high", "静息心率连续偏高"),
        ("ln_hrv", "hrv_ms", math.log, -1.5, "low", "HRV（对数）连续偏低"),
        ("respiratory_rate", "respiratory_rate", None, 1.0, "high", "呼吸率连续偏高"),
        ("spo2_pct", "spo2_pct", None, -1.5, "low", "血氧连续偏低"),
    )

    signals = []
    evaluated = 0
    missing = []
    confidences = []

    for key, col, transform, threshold, direction, label in checks:
        recent_points = [
            (r["day"], r[col])
            for r in recent_3
            if r.get(col) is not None and (transform is None or r[col] > 0)
        ]
        if len(recent_points) < 2:
            missing.append(key)
            continue
        last_two = recent_points[-2:]
        bstats = baseline_stats(col, last_two[0][0], transform)
        if bstats is None:
            missing.append(key)
            continue
        mu, sigma, window_days, conf = bstats
        evaluated += 1
        confidences.append(conf)
        day_gap = (day_of(last_two[1][0]) - day_of(last_two[0][0])).days
        if day_gap > 2:
            continue

        z_values = []
        triggered = True
        for _, raw_val in last_two:
            val_t = transform(raw_val) if transform else raw_val
            if key == "spo2_pct":
                z_val = (val_t - mu) / sigma if sigma >= 1e-6 else 0.0
                hit = (
                    (z_val <= threshold and (mu - val_t) >= 0.8)
                    or (mu - val_t) >= 1.5
                    or raw_val < 95.0
                )
            else:
                z_val = (val_t - mu) / sigma if sigma >= 1e-6 else 0.0
                hit = (z_val >= threshold) if direction == "high" else (z_val <= threshold)
            z_values.append(round(z_val, 2))
            if not hit:
                triggered = False
        if triggered:
            signals.append(
                {
                    "signal": key,
                    "label": label,
                    "days": [d for d, _ in last_two],
                    "values": [round(v, 2) for _, v in last_two],
                    "z_scores": z_values,
                    "baseline_window_days": window_days,
                }
            )

    active_count = len(signals)
    if active_count >= 3:
        status = "elevated_alert"
    elif active_count >= 2:
        status = "mild_warning"
    elif active_count == 1:
        status = "single_signal_watch"
    elif evaluated == 0:
        status = "insufficient_data"
    else:
        status = "clear"

    if evaluated == 0:
        confidence = "none"
    elif "low" in confidences or evaluated < 2:
        confidence = "low"
    elif all(c == "high" for c in confidences) and evaluated >= 3:
        confidence = "high"
    else:
        confidence = "medium"

    return {
        "status": status,
        "triggered_count": active_count,
        "evaluated_signals": evaluated,
        "confidence": confidence,
        "missing_factors": missing,
        "signals": signals,
        "disclaimer": "多信号连续偏离仅作为恢复与作息关注提示，不构成医疗诊断。",
    }


def compute_readiness(
    measurements, stages, sleep_debt_info, baseline_z, acwr_info
):
    """Explainable 4-factor readiness score (0-100) with dynamic weight renormalization.

    Weights: sleep duration & stages (35%), lnHRV z-score (30%),
             RHR z-score (20%), yesterday training load (15%).
    """
    components = {}
    missing = []
    target_sleep = sleep_debt_info.get("target_sleep_hours") or DEFAULT_SLEEP_TARGET_HOURS

    # Factor 1: Sleep duration & stages (35%)
    asleep = measurements.get("total_sleep_hours")
    if asleep is not None:
        duration_score = clamp((asleep / target_sleep) * 100.0, 0.0, 100.0)
        deep_pct = stages.get("deep_pct")
        rem_pct = stages.get("rem_pct")
        if deep_pct is not None or rem_pct is not None:
            # Ideal reference: deep ~20%, REM ~22%
            sub_scores = []
            if deep_pct is not None:
                sub_scores.append(clamp((deep_pct / 20.0) * 100.0, 30.0, 100.0))
            if rem_pct is not None:
                sub_scores.append(clamp((rem_pct / 22.0) * 100.0, 30.0, 100.0))
            stage_score = mean(sub_scores)
            sleep_score = 0.7 * duration_score + 0.3 * stage_score
        else:
            sleep_score = duration_score
        components["sleep"] = {
            "score": round(sleep_score, 1),
            "base_weight": READINESS_WEIGHTS["sleep"],
            "detail": {
                "total_sleep_hours": round(asleep, 2),
                "target_sleep_hours": round(target_sleep, 2),
                "deep_pct": deep_pct,
                "rem_pct": rem_pct,
            },
        }
    else:
        missing.append("sleep")

    # Factor 2: lnHRV vs 30d baseline Z-score (30%)
    z_metrics = baseline_z.get("metrics", {})
    if "ln_hrv" in z_metrics:
        z_hrv = z_metrics["ln_hrv"]["z_score"]
        # z = 0 -> 78, z = +1 -> 93, z = -1 -> 63, z = -2 -> 48
        hrv_score = clamp(78.0 + z_hrv * 15.0, 15.0, 100.0)
        components["ln_hrv"] = {
            "score": round(hrv_score, 1),
            "base_weight": READINESS_WEIGHTS["ln_hrv"],
            "detail": {
                "z_score": z_hrv,
                "current_hrv_ms": z_metrics["ln_hrv"]["current"],
                "baseline_window_days": z_metrics["ln_hrv"]["baseline_window_days"],
            },
        }
    else:
        missing.append("ln_hrv")

    # Factor 3: RHR vs 30d baseline Z-score (20%, lower is better)
    if "resting_heart_rate" in z_metrics:
        z_rhr = z_metrics["resting_heart_rate"]["z_score"]
        rhr_score = clamp(78.0 - z_rhr * 15.0, 15.0, 100.0)
        components["resting_heart_rate"] = {
            "score": round(rhr_score, 1),
            "base_weight": READINESS_WEIGHTS["resting_heart_rate"],
            "detail": {
                "z_score": z_rhr,
                "current_rhr": z_metrics["resting_heart_rate"]["current"],
                "baseline_window_days": z_metrics["resting_heart_rate"][
                    "baseline_window_days"
                ],
            },
        }
    else:
        missing.append("resting_heart_rate")

    # Factor 4: Yesterday training load (15%)
    has_load_data = (
        acwr_info.get("workouts_7d", 0) > 0
        or acwr_info.get("history_span_days", 0) > 0
    )
    if has_load_data:
        y_trimp = acwr_info.get("yesterday_trimp", 0.0)
        acwr = acwr_info.get("acwr")
        load_score = clamp(100.0 - (y_trimp / TRIMP_HIGH_DAILY_REF) * 55.0, 25.0, 100.0)
        if acwr is not None and acwr > 1.5:
            load_score = clamp(load_score - 15.0, 15.0, 100.0)
        elif acwr is not None and acwr > 1.3:
            load_score = clamp(load_score - 7.0, 20.0, 100.0)
        components["training_load"] = {
            "score": round(load_score, 1),
            "base_weight": READINESS_WEIGHTS["training_load"],
            "detail": {
                "yesterday_trimp": y_trimp,
                "acwr": acwr,
                "zone": acwr_info.get("zone"),
            },
        }
    else:
        missing.append("training_load")

    if not components:
        return {
            "score": None,
            "band": "insufficient_data",
            "confidence": "none",
            "missing_factors": missing,
            "components": {},
        }

    total_weight = sum(item["base_weight"] for item in components.values())
    weighted_sum = 0.0
    for item in components.values():
        eff_weight = item["base_weight"] / total_weight
        contribution = item["score"] * eff_weight
        item["effective_weight"] = round(eff_weight, 4)
        item["contribution"] = round(contribution, 2)
        weighted_sum += contribution

    score = round(clamp(weighted_sum, 0.0, 100.0))
    if score >= 75:
        band = "green"
    elif score >= 55:
        band = "yellow"
    else:
        band = "red"

    n_factors = len(components)
    base_conf = baseline_z.get("confidence", "none")
    if n_factors == 4 and base_conf in ("high", "medium"):
        confidence = base_conf
    elif n_factors >= 3 and base_conf != "none":
        confidence = "medium" if base_conf in ("high", "medium") else "low"
    elif n_factors >= 2:
        confidence = "low"
    else:
        confidence = "low"

    return {
        "score": score,
        "band": band,
        "confidence": confidence,
        "missing_factors": missing,
        "components": components,
    }


def summary(store, args, today):
    start, end = range_of(args, today, 7)
    with store.connect() as connection:
        data = series(connection, start, end)
        baseline = means(series(connection, start - 30 * ONE_DAY, start - ONE_DAY))
    averages = means(data)
    totals = {
        key: round(sum(row[key] for row in data if row[key] is not None), 3)
        for key in (*sorted(CUMULATIVE), *SLEEP_FIELDS)
        if key in averages
    }
    delta = {
        key: round(value - baseline[key], 3)
        for key, value in averages.items()
        if key in baseline
    }
    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "days_with_data": len(data),
        "daily": data,
        "totals": totals,
        "daily_average": averages,
        "baseline_30_days": baseline,
        "average_change_from_baseline": delta,
    }


def condition(args):
    kind = args.get("workout_type")
    if kind is None:
        return "", ()
    kind = workout_kind(kind)
    return " AND workout_type=?", (kind,)


def list_workouts(store, args, today):
    limit = args.get("limit", 20)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise InputError("limit 须为 1–100")
    where, params = condition(args)
    if "start_date" in args or "end_date" in args:
        start, end = range_of(args, today, 90)
        where += " AND workout_day BETWEEN ? AND ?"
        params += (start.isoformat(), end.isoformat())
    with store.connect() as connection:
        result = rows(
            connection.execute(
                f"SELECT {', '.join(WORKOUT_FIELDS)} FROM workouts WHERE 1=1{where} "
                "ORDER BY workout_day DESC, julianday(start_at) DESC, id DESC LIMIT ?",
                (*params, limit),
            )
        )
    return {"workouts": result}


def periods_ending(today, unit, count):
    if unit == "week":
        earliest = today - today.weekday() * ONE_DAY
        for index in range(count):
            start = earliest - index * 7 * ONE_DAY
            yield start, min(start + 6 * ONE_DAY, today)
    else:
        end = today
        for _ in range(count):
            start = end.replace(day=1)
            yield start, end
            end = start - ONE_DAY


def trends(store, args, today):
    unit, count = args.get("granularity", "week"), args.get("periods", 8)
    if unit not in ("week", "month") or type(count) is not int or not 1 <= count <= 24:
        raise InputError("granularity 须为 week 或 month，periods 须为 1–24")
    where, params = condition(args)
    periods = []
    with store.connect() as connection:
        goals = dict(
            connection.execute(
                "SELECT goal_key,target_value FROM fitness_goals WHERE enabled=1"
            )
        )
        rhr_row = connection.execute(
            """SELECT AVG(resting_heart_rate) FROM daily_metrics
               WHERE day BETWEEN ? AND ? AND resting_heart_rate IS NOT NULL""",
            ((today - 29 * ONE_DAY).isoformat(), today.isoformat()),
        ).fetchone()
        baseline_rhr = rhr_row[0] if rhr_row and rhr_row[0] is not None else None
        for start, end in periods_ending(today, unit, count):
            data = dict(
                connection.execute(
                    f"""SELECT COUNT(*) AS workouts, SUM(duration_sec) AS duration_sec,
                    ROUND(SUM(distance_km),3) AS distance_km,
                    ROUND(SUM(CASE WHEN workout_type='running' THEN distance_km END),3)
                    AS running_km, ROUND(SUM(active_energy_kcal),3) AS active_energy_kcal
                    FROM workouts WHERE workout_day BETWEEN ? AND ?{where}""",
                    (start.isoformat(), end.isoformat(), *params),
                ).fetchone()
            )
            period_workouts = workout_series(connection, start, end, where, params)
            data["trimp"] = round(
                sum(session_trimp(w, baseline_rhr) for w in period_workouts), 2
            )
            data.update(start_date=start.isoformat(), end_date=end.isoformat())
            if unit == "week":
                data["goal_progress_pct"] = {
                    key: round(100 * (data[field] or 0) / goals[key], 1)
                    for key, field in (
                        ("weekly_running_km", "running_km"),
                        ("weekly_workouts", "workouts"),
                    )
                    if goals.get(key, 0) > 0
                    and (
                        not params
                        or (key == "weekly_running_km" and params == ("running",))
                    )
                }
            periods.append(data)
        acwr_info = training_load_acwr(connection, today, where, params)
    return {
        "granularity": unit,
        "periods": periods[::-1],
        "training_load_acwr": acwr_info,
        "confidence": acwr_info["confidence"],
        "missing_factors": acwr_info["missing_factors"],
    }


def recovery(store, args, today):
    start, end = range_of(args, today, 7)
    with store.connect() as connection:
        measurements = means(series(connection, start, end))
        baseline = means(series(connection, start - 30 * ONE_DAY, start - ONE_DAY))
        load = dict(
            connection.execute(
                """SELECT COUNT(*) AS workouts, COALESCE(SUM(duration_sec),0) AS duration_sec,
            COUNT(CASE WHEN workout_type='hiit' OR avg_heart_rate>=150 THEN 1 END)
            AS high_intensity_workouts,
            COALESCE(SUM(CASE WHEN workout_type='hiit' OR avg_heart_rate>=150
                             THEN duration_sec ELSE 0 END),0) AS high_intensity_duration_sec
            FROM workouts WHERE workout_day BETWEEN ? AND ?""",
                (start.isoformat(), end.isoformat()),
            ).fetchone()
        )
        stages = {}
        for field in ("deep_hours", "rem_hours"):
            value = connection.execute(
                f"SELECT 100*SUM({field})/NULLIF(SUM(total_sleep_hours),0) FROM sleep_sessions "
                f"WHERE sleep_day BETWEEN ? AND ? AND {field} IS NOT NULL",
                (start.isoformat(), end.isoformat()),
            ).fetchone()[0]
            if value is not None:
                stages[field.replace("_hours", "_pct")] = round(value, 1)

        baseline_z = rolling_baseline_zscores(connection, end)
        sleep_debt = sleep_debt_and_consistency(connection, end)
        acwr_info = training_load_acwr(connection, end)
        warnings = early_anomaly_warnings(connection, end)

    changes = {
        key: round(measurements[key] - baseline[key], 2)
        for key in ("resting_heart_rate", "hrv_ms")
        if key in measurements and key in baseline
    }
    readiness = compute_readiness(
        measurements, stages, sleep_debt, baseline_z, acwr_info
    )

    missing_factors = sorted(
        set(readiness["missing_factors"])
        | set(baseline_z["missing_factors"])
        | set(sleep_debt["missing_factors"])
    )
    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "average": measurements,
        "sleep_stage_pct": stages,
        "change_from_baseline": changes,
        "training_load": load,
        "recovery_score": readiness["score"],
        "readiness": readiness,
        "baseline_zscores": baseline_z,
        "sleep_debt": sleep_debt,
        "training_load_acwr": acwr_info,
        "early_warnings": warnings,
        "confidence": readiness["confidence"],
        "missing_factors": missing_factors,
        "note": "评分基于睡眠、静息心率、HRV 与训练负荷，供个人记录参考，非医疗诊断。",
    }
