"""Read-only health reports, period comparisons and recovery indicators."""

from datetime import timedelta
from statistics import mean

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


def means(data):
    result = {}
    for key in (*METRICS, *SLEEP_FIELDS):
        values = [row[key] for row in data if row[key] is not None]
        if values:
            result[key] = round(mean(values), 3)
    return result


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
    return {"granularity": unit, "periods": periods[::-1]}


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
    changes = {
        key: round(measurements[key] - baseline[key], 2)
        for key in ("resting_heart_rate", "hrv_ms")
        if key in measurements and key in baseline
    }
    with store.connect() as connection:
        stages = {}
        for field in ("deep_hours", "rem_hours"):
            value = connection.execute(
                f"SELECT 100*SUM({field})/NULLIF(SUM(total_sleep_hours),0) FROM sleep_sessions "
                f"WHERE sleep_day BETWEEN ? AND ? AND {field} IS NOT NULL",
                (start.isoformat(), end.isoformat()),
            ).fetchone()[0]
            if value is not None:
                stages[field.replace("_hours", "_pct")] = round(value, 1)
    asleep = measurements.get("total_sleep_hours")
    score = None
    if asleep is not None:
        score = min(100, asleep / 8 * 100)
        score -= max(0, changes.get("resting_heart_rate", 0)) * 2
        if baseline.get("hrv_ms"):
            score -= max(0, -changes.get("hrv_ms", 0)) / baseline["hrv_ms"] * 20
        score -= min(
            15, load["high_intensity_duration_sec"] / ((end - start).days + 1) / 240
        )
        score = round(max(0, score))
    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "average": measurements,
        "sleep_stage_pct": stages,
        "change_from_baseline": changes,
        "training_load": load,
        "recovery_score": score,
        "note": "评分基于睡眠、静息心率、HRV 与训练负荷，供个人记录参考，非医疗诊断。",
    }
