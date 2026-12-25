"""Digest builders and dual-mode plugin view renderers for Apple Health."""

from __future__ import annotations

import html
import json
from datetime import date, datetime, timedelta
from math import isfinite
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

import neko_plugin_sdk
from neko_plugin_sdk import (
    DigestFact,
    DigestItem,
    DigestRequest,
    ViewPayload,
    ViewRenderContext,
)

from . import analytics
from .adapters import InputError, day_of

ONE_DAY = timedelta(days=1)

_BAND_META = {
    "green": ("恢复良好", "ok"),
    "yellow": ("轻度疲劳", "warn"),
    "red": ("恢复不足", "danger"),
    "insufficient_data": ("数据不足", "neutral"),
}

_ACWR_LABELS = {
    "sweet_spot": "负荷适中",
    "caution": "需关注恢复",
    "overload_risk": "存在过载风险",
    "detraining": "近期负荷偏低",
}


_SLEEP_STAGE_SERIES = (
    ("deep_hours", "深睡", "deep"),
    ("core_hours", "核心", "mid"),
    ("rem_hours", "快速眼动", "accent"),
    ("awake_hours", "清醒", "warn"),
)


def _safe_date(raw: Any, fallback: date) -> date:
    if isinstance(raw, str) and raw.strip():
        try:
            return day_of(raw.strip())
        except InputError:
            return fallback
    return fallback


def _safe_days(raw: Any, default: int, low: int = 1, high: int = 30) -> int:
    if type(raw) is int and low <= raw <= high:
        return raw
    return default


def _fmt_hours(hours: float | None) -> str:
    if hours is None:
        return "—"
    return f"{hours:.1f}h"


def _sleep_sparkline(rows, date_key, label):
    points = [
        (row[date_key], float(hours))
        for row in rows
        if (hours := row.get("total_sleep_hours")) is not None and isfinite(hours)
    ][:31]
    if len(points) < 2:
        return None
    dates, values = zip(*points, strict=True)
    return {"label": label, "values": list(values), "dates": list(dates), "unit": "小时"}


def _sleep_chart_detail(row, stages):
    meta = []
    for key, label in (("bedtime_at", "入睡"), ("wakeup_at", "醒来")):
        if stamp := row.get(key):
            try:
                clock = datetime.fromisoformat(stamp).strftime("%H:%M")
            except ValueError:
                continue
            meta.append({"label": label, "value": clock})
    if (efficiency := row.get("efficiency_pct")) is not None:
        meta.append({"label": "睡眠效率", "value": f"{efficiency:.1f}%"})

    # Distinguish unrecorded stages from measured zeroes. The host computes
    # shares from the recorded stack, including awake time.
    missing = [
        {"key": key, "value_display": "—", "share_display": "—", "note": "未记录"}
        for key, _, _ in _SLEEP_STAGE_SERIES
        if key not in stages
    ]
    detail = {}
    if meta:
        detail["meta"] = meta
    if missing:
        detail["summary"] = (
            "分期记录不完整，占比按已记录的分期计算。"
            if stages else "本晚仅有总睡眠时长，未记录睡眠分期。"
        )
        detail["breakdown"] = missing
    return detail


def _sleep_stacked_bars(rows):
    if "stacked_bars" not in getattr(neko_plugin_sdk, "VIEW_DECLARATIVE_BLOCKS", ()):
        return None

    items = []
    has_sleep_stages = False
    for row in rows:
        total = row.get("total_sleep_hours")
        if total is None or not isfinite(total):
            continue
        stages = {
            key: value
            for key, _, _ in _SLEEP_STAGE_SERIES
            if (value := row.get(key)) is not None
        }
        has_sleep_stages = has_sleep_stages or any(
            value > 0 for key, value in stages.items() if key != "awake_hours"
        )
        item = {
            "date": row["sleep_day"],
            "total": total,
            "segments": {key: stages.get(key, 0) for key, _, _ in _SLEEP_STAGE_SERIES},
        }
        if detail := _sleep_chart_detail(row, stages):
            item["detail"] = detail
        items.append(item)

    # Without any asleep stages, a set of empty/awake-only stacks is less
    # useful than the existing total-sleep trend. No chart key receives None.
    if not has_sleep_stages:
        return None
    return {
        "label": "近 7 日睡眠分期",
        "unit": "h",
        "series": [
            {"key": key, "label": label, "tone_slot": tone_slot}
            for key, label, tone_slot in _SLEEP_STAGE_SERIES
        ],
        "items": items,
        "target": {"value": analytics.DEFAULT_SLEEP_TARGET_HOURS, "label": "总睡眠目标"},
        "summary_line": "按醒来日期展示；清醒计入柱高，不计入总睡眠。",
    }


def _fmt_steps(steps: float | int | None) -> str:
    if steps is None:
        return "—"
    return f"{int(round(steps)):,}"


def _fmt_delta(val: float | None, unit: str = "", precision: int = 1) -> str:
    if val is None:
        return ""
    sign = "+" if val > 0 else ""
    if precision == 0:
        return f"{sign}{int(round(val))}{unit}"
    return f"{sign}{val:.{precision}f}{unit}"


def _fmt_z_delta(metric: dict[str, Any] | None) -> str:
    if not isinstance(metric, dict):
        return ""
    z = metric.get("z_score")
    if z is None:
        return ""
    sign = "+" if z > 0 else ""
    return f"Z {sign}{z:.1f}"


def _tone_for_sleep(hours: float | None, target: float) -> str:
    if hours is None:
        return "neutral"
    if hours >= target - 0.5:
        return "ok"
    if hours >= target - 1.5:
        return "warn"
    return "danger"


def _tone_for_z(z: float | None, *, higher_better: bool) -> str:
    if z is None:
        return "neutral"
    signed = z if higher_better else -z
    if signed >= -0.8:
        return "ok"
    if signed >= -1.5:
        return "warn"
    return "danger"


def _parse_local_minutes(iso_str: str | None, zone: ZoneInfo) -> float | None:
    """Convert ISO timestamp to shifted minutes relative to 18:00 of the sleep night.

    Values in [0, 1440) represent 18:00 -> next day 18:00 (so 23:30 = 330, 07:00 = 780).
    """
    if not iso_str or not isinstance(iso_str, str):
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(zone)
    mins = dt.hour * 60 + dt.minute + dt.second / 60.0
    shifted = mins - 18 * 60
    if shifted < 0:
        shifted += 24 * 60
    return shifted


def _fmt_clock(iso_str: str | None, zone: ZoneInfo) -> str:
    if not iso_str or not isinstance(iso_str, str):
        return "--:--"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return "--:--"
    if dt.tzinfo is not None:
        dt = dt.astimezone(zone)
    return dt.strftime("%H:%M")


def _extract_alerts(
    recovery_data: dict[str, Any],
    *,
    latest_sleep: float | None = None,
    sleep_target: float = analytics.DEFAULT_SLEEP_TARGET_HOURS,
) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    ew = recovery_data.get("early_warnings") or {}
    ew_status = ew.get("status")
    if ew_status in ("elevated_alert", "mild_warning"):
        sig_labels = "、".join(s["label"] for s in (ew.get("signals") or [])[:3])
        alerts.append(
            {
                "tone": "danger" if ew_status == "elevated_alert" else "warn",
                "title": "多信号连续偏离提醒",
                "text": (
                    f"连续 2 天检测到多项恢复信号偏离基线（{sig_labels}）。"
                    if sig_labels
                    else "连续 2 天检测到多项恢复信号偏离个人基线。"
                ),
                "suggestion": "建议今日降低训练强度、优先补觉与补水；本提示非医疗诊断。",
            }
        )
    elif ew_status == "single_signal_watch":
        sig = (ew.get("signals") or [{}])[0]
        if sig.get("label"):
            alerts.append(
                {
                    "tone": "info",
                    "title": "单项信号观察",
                    "text": f"{sig['label']}，建议结合近期作息与运动量观察。",
                    "suggestion": "保持规律入睡，明日继续跟踪变化。",
                }
            )

    sd = recovery_data.get("sleep_debt") or {}
    debt = sd.get("sleep_debt_7d_hours")
    if isinstance(debt, (int, float)) and debt >= 3.0:
        alerts.append(
            {
                "tone": "warn",
                "title": "睡眠债务累积",
                "text": f"近 7 日累计缺觉约 {debt:.1f} 小时（目标 {sleep_target:.1f}h/晚）。",
                "suggestion": "未来 2–3 晚建议每晚提前 30–45 分钟上床分批补觉。",
            }
        )
    elif latest_sleep is not None and latest_sleep < sleep_target - 1.5:
        alerts.append(
            {
                "tone": "warn",
                "title": "昨夜睡眠偏短",
                "text": f"最近一晚仅睡 {latest_sleep:.1f} 小时，低于目标 {sleep_target:.1f} 小时。",
                "suggestion": "今日可安排短时午休或减少高强度训练。",
            }
        )

    bed_var = sd.get("bedtime_variability_min")
    if isinstance(bed_var, (int, float)) and bed_var > 45:
        alerts.append(
            {
                "tone": "info",
                "title": "入睡时间波动较大",
                "text": f"近 7 日入睡时间标准差约 {int(round(bed_var))} 分钟。",
                "suggestion": "尽量固定起床时间，并将入睡窗口控制在 30 分钟以内。",
            }
        )

    acwr = recovery_data.get("training_load_acwr") or {}
    if acwr.get("mode") == "ewma_acwr":
        zone_name = acwr.get("zone")
        val = acwr.get("acwr")
        if zone_name == "overload_risk" and val is not None:
            alerts.append(
                {
                    "tone": "danger",
                    "title": "短期训练负荷偏高",
                    "text": f"当前 ACWR 为 {val:.2f}（>1.5），存在短期过载风险。",
                    "suggestion": "建议安排 1–2 天低强度主动恢复或休息日。",
                }
            )
        elif zone_name == "caution" and val is not None:
            alerts.append(
                {
                    "tone": "warn",
                    "title": "训练负荷上升较快",
                    "text": f"当前 ACWR 为 {val:.2f}（1.3–1.5），进入负荷关注区间。",
                    "suggestion": "今日训练建议控制强度并确保充足睡眠恢复。",
                }
            )

    if not alerts:
        readiness = recovery_data.get("readiness") or {}
        band = readiness.get("band")
        if band == "green":
            alerts.append(
                {
                    "tone": "ok",
                    "title": "恢复状态良好",
                    "text": "睡眠、心率/HRV 与训练负荷整体平稳，未发现显著异常偏离。",
                    "suggestion": "可按原计划开展中高强度训练或日常活动。",
                }
            )
        elif band == "yellow":
            alerts.append(
                {
                    "tone": "warn",
                    "title": "轻度疲劳提示",
                    "text": "综合恢复度处于中等区间，部分生理指标略偏离个人基线。",
                    "suggestion": "建议以有氧 Zone 2 或技术训练为主，控制总时长。",
                }
            )
        elif band == "red":
            alerts.append(
                {
                    "tone": "danger",
                    "title": "恢复不足提示",
                    "text": "综合恢复度偏低，身体需要更多修复时间。",
                    "suggestion": "优先补觉与轻度拉伸散步，暂缓高强度间歇训练。",
                }
            )
    return alerts


def _digest_facts(request, as_of, sleep, baselines, load):
    if not request.include_facts or request.max_fact_chars <= 0:
        return []
    facts = []
    remaining = min(320, request.max_fact_chars)

    def add(fact_id, text, *, kind="metric", tone="neutral", observed=as_of):
        nonlocal remaining
        if len(text) <= min(120, remaining):
            facts.append(
                DigestFact(
                    fact_id=fact_id,
                    domain="health",
                    text=text,
                    kind=kind,
                    tone=tone,
                    sensitivity="personal",
                    as_of=observed,
                )
            )
            remaining -= len(text)

    debt = sleep.get("sleep_debt_7d_hours")
    if debt is not None and isfinite(debt):
        add(
            "sleep-debt-7d",
            f"近 7 日有 {sleep['nights_recorded']} 晚睡眠记录；"
            f"较每晚 {sleep['target_sleep_hours']:.1f} 小时目标累计少 {debt:.1f} 小时。",
            tone="warn" if debt >= 3 else "neutral",
        )
    metrics = baselines.get("metrics", {})
    for key, fact_id, label, unit in (
        ("ln_hrv", "hrv-baseline", "HRV", "ms"),
        ("resting_heart_rate", "resting-hr-baseline", "静息心率", "bpm"),
    ):
        if (
            (metric := metrics.get(key))
            and isfinite(metric["z_score"])
            and isfinite(metric["current"])
        ):
            basis = "（对数）" if key == "ln_hrv" else ""
            add(
                fact_id,
                f"最近 {label} 为 {metric['current']:.1f} {unit}，{basis}"
                f"相对前 {metric['baseline_window_days']} 日基线 Z 值 {metric['z_score']:+.2f}"
                f"（{metric['sample_days']} 个基线样本）。",
                kind="trend",
                observed=metric["as_of"],
                tone=_tone_for_z(metric["z_score"], higher_better=key == "ln_hrv"),
            )
    acwr = load.get("acwr")
    if load.get("mode") == "ewma_acwr" and acwr is not None and isfinite(acwr):
        elevated = load.get("zone") in {"caution", "overload_risk"}
        add(
            "training-load-acwr",
            f"近 7 日记录 {load['workouts_7d']} 次训练，"
            f"急慢性训练负荷比（ACWR）为 {acwr:.2f}。",
            kind="alert" if elevated else "trend",
            tone="warn" if elevated else "neutral",
        )
    return facts


def build_dreaming_digest(
    store, request: DigestRequest, today: date
) -> DigestItem | None:
    end = _safe_date(request.end_date, today)
    # Offline evidence only: read local measurements, not the card or its advice.
    with store.connect() as connection:
        facts = _digest_facts(
            request,
            end.isoformat(),
            analytics.sleep_debt_and_consistency(connection, end),
            analytics.rolling_baseline_zscores(connection, end),
            analytics.training_load_acwr(connection, end),
        )
    if facts:
        return DigestItem(
            section_id="apple_health_dreaming", title="健康与训练事实", facts=facts
        )
    return None


def build_daily_digest(store, request: DigestRequest, today: date) -> DigestItem:
    # Activity follows the host's already-offset range; sleep is indexed by wake date.
    activity_day = _safe_date(request.end_date or request.start_date, today - ONE_DAY)
    briefing_day = _safe_date(request.period_key, activity_day + ONE_DAY)
    activity_iso = activity_day.isoformat()
    briefing_iso = briefing_day.isoformat()
    prefix = "昨日" if activity_day == briefing_day - ONE_DAY else ""
    activity_label = f"{prefix}活动（{activity_day:%m-%d}）"
    last_sync = store.last_success() or ""

    day_summary = analytics.summary(
        store, {"end_date": activity_iso, "days": 1}, activity_day
    )
    day_row = day_summary["daily"][0] if day_summary["daily"] else {}
    with store.connect() as connection:
        morning_rows = analytics.series(connection, briefing_day, briefing_day)
        morning_row = morning_rows[0] if morning_rows else {}
        if morning_row.get("total_sleep_hours") is not None:
            recovery_day, recovery_row = briefing_day, morning_row
        else:
            recovery_day, recovery_row = activity_day, day_row
        sleep_rows = analytics.sleep_series(
            connection, recovery_day - 6 * ONE_DAY, recovery_day
        )

    workouts_resp = analytics.list_workouts(
        store,
        {"start_date": activity_iso, "end_date": activity_iso, "limit": 20},
        activity_day,
    )
    day_workouts = workouts_resp.get("workouts") or []

    if not (recovery_row or day_workouts):
        return DigestItem(
            section_id="apple_health_daily",
            title="每日健康与恢复总结",
            subtitle=f"昨晚睡眠（{briefing_day:%m-%d} 醒来）待同步 · {activity_label}暂无记录",
            status="empty",
            badge={"label": "待同步", "tone": "neutral"},
            summary="尚未同步到苹果健康数据，请在手机端执行快捷指令或等待自动同步。",
            highlights=["可在插件设置页点击「立即拉取同步」或检查手机端同步配置。"],
            detail_view={
                "view_id": "daily_dashboard",
                "params": {"date": briefing_iso, "days": 7},
                "label": "打开健康看板",
            },
            ask_prompt="帮我检查苹果健康同步状态和最近可用数据的恢复情况",
            data_as_of=last_sync,
        )

    recovery_iso = recovery_day.isoformat()
    sleep_h = recovery_row.get("total_sleep_hours")
    if recovery_day == briefing_day:
        sleep_label = f"昨晚睡眠（{briefing_day:%m-%d} 醒来）"
        recovery_label = f"今晨恢复（{briefing_day:%m-%d}）"
    else:
        sleep_label = (
            f"上次睡眠（{recovery_day:%m-%d} 醒来）"
            if sleep_h is not None
            else "昨晚睡眠待同步"
        )
        recovery_label = f"恢复回顾（{recovery_day:%m-%d}）"
    subtitle = f"{sleep_label} · {recovery_label} · {activity_label}"
    if recovery_day != briefing_day and sleep_h is not None:
        subtitle = f"昨晚睡眠待同步 · {subtitle}"

    rec = analytics.recovery(store, {"days": 1, "end_date": recovery_iso}, recovery_day)
    readiness = rec.get("readiness") or {}
    score = readiness.get("score")
    band = readiness.get("band", "insufficient_data")
    band_label, band_tone = _BAND_META.get(band, ("参考中", "neutral"))

    steps = day_row.get("steps")
    hrv = recovery_row.get("hrv_ms")
    rhr = recovery_row.get("resting_heart_rate")

    bz = (rec.get("baseline_zscores") or {}).get("metrics") or {}
    hrv_z = bz.get("ln_hrv")
    rhr_z = bz.get("resting_heart_rate")
    sd = rec.get("sleep_debt") or {}
    sleep_target = sd.get("target_sleep_hours") or analytics.DEFAULT_SLEEP_TARGET_HOURS

    metrics: list[dict[str, Any]] = []
    if score is not None:
        metrics.append(
            {
                "label": "恢复度",
                "value": f"{score} 分",
                "tone": band_tone,
                "delta": band_label,
            }
        )
    if sleep_h is not None:
        sleep_delta = _fmt_delta(sleep_h - sleep_target, "h")
        metrics.append(
            {
                "label": "睡眠",
                "value": _fmt_hours(sleep_h),
                "tone": _tone_for_sleep(sleep_h, sleep_target),
                "delta": f"距目标 {sleep_delta}" if sleep_delta else "",
            }
        )
    if steps is not None:
        base_steps = (day_summary.get("baseline_30_days") or {}).get("steps")
        step_delta = (
            _fmt_delta(steps - base_steps, "", precision=0)
            if base_steps is not None
            else ""
        )
        metrics.append(
            {
                "label": "步数",
                "value": _fmt_steps(steps),
                "tone": "ok"
                if steps >= 8000
                else ("neutral" if steps >= 4000 else "warn"),
                "delta": f"较均 {step_delta}" if step_delta else "",
            }
        )
    if hrv is not None:
        metrics.append(
            {
                "label": "HRV",
                "value": f"{hrv:.0f} ms",
                "tone": _tone_for_z(
                    hrv_z["z_score"] if isinstance(hrv_z, dict) else None,
                    higher_better=True,
                ),
                "delta": _fmt_z_delta(hrv_z),
            }
        )
    elif rhr is not None:
        metrics.append(
            {
                "label": "静息心率",
                "value": f"{rhr:.0f} bpm",
                "tone": _tone_for_z(
                    rhr_z["z_score"] if isinstance(rhr_z, dict) else None,
                    higher_better=False,
                ),
                "delta": _fmt_z_delta(rhr_z),
            }
        )

    highlights: list[str] = []
    if day_workouts:
        total_min = int(round(sum(w["duration_sec"] for w in day_workouts) / 60))
        kinds = "、".join(sorted({w["workout_type"] for w in day_workouts}))
        highlights.append(
            f"完成 {len(day_workouts)} 次训练（{kinds}，合计 {total_min} 分钟）"
        )
    if rhr is not None and hrv is not None:
        rhr_note = f"静息心率 {rhr:.0f} bpm"
        if isinstance(rhr_z, dict):
            rhr_note += f"（{_fmt_z_delta(rhr_z)}）"
        highlights.append(rhr_note)
    debt = sd.get("sleep_debt_7d_hours")
    if isinstance(debt, (int, float)) and debt > 0:
        highlights.append(f"近 7 日累计睡眠债务 {debt:.1f} 小时")

    raw_alerts = _extract_alerts(rec, latest_sleep=sleep_h, sleep_target=sleep_target)
    brief_alerts = [
        {"tone": a["tone"], "text": a["text"]}
        for a in raw_alerts
        if a["tone"] in ("warn", "danger")
    ][:3]

    summary_parts = []
    if score is not None:
        summary_parts.append(f"恢复度 {score} 分（{band_label}）")
    if sleep_h is not None:
        summary_parts.append(f"{sleep_label} {sleep_h:.1f}h")
    if steps is not None:
        summary_parts.append(f"步数 {_fmt_steps(steps)}")
    if day_workouts:
        summary_parts.append(f"训练 {len(day_workouts)} 次")
    summary_text = (
        "，".join(summary_parts) + "。" if summary_parts else "已同步健康记录。"
    )

    if sleep_chart := _sleep_stacked_bars(sleep_rows):
        sparkline = {
            "kind": "stacked_bars",
            **sleep_chart,
            "values": [item["total"] for item in sleep_chart["items"]],
            "dates": [item["date"] for item in sleep_chart["items"]],
        }
    else:
        sparkline = _sleep_sparkline(sleep_rows, "sleep_day", "近 7 天睡眠时长")

    badge_label = f"恢复 {score}" if score is not None else band_label
    return DigestItem(
        section_id="apple_health_daily",
        title="每日健康与恢复总结",
        subtitle=subtitle,
        status="ok",
        badge={"label": badge_label, "tone": band_tone},
        summary=summary_text,
        metrics=metrics[:4],
        highlights=highlights[:3],
        alerts=brief_alerts,
        sparkline=sparkline,
        detail_view={
            "view_id": "daily_dashboard",
            "params": {"date": recovery_iso, "days": 7},
            "label": "查看健康看板",
        },
        ask_prompt=f"结合 {recovery_iso} 的睡眠与 HRV，以及 {activity_iso} 的活动，分析恢复情况并给出训练建议",
        data_as_of=last_sync or recovery_iso,
        facts=_digest_facts(
            request,
            recovery_iso,
            sd,
            rec["baseline_zscores"],
            rec["training_load_acwr"],
        ),
    )


def build_weekly_digest(store, request: DigestRequest, today: date) -> DigestItem:
    end = _safe_date(request.end_date, today)
    start = _safe_date(request.start_date, end - 6 * ONE_DAY)
    if start > end:
        start = end - 6 * ONE_DAY
    start_iso, end_iso = start.isoformat(), end.isoformat()
    last_sync = store.last_success() or ""

    week_summary = analytics.summary(
        store, {"start_date": start_iso, "end_date": end_iso}, end
    )
    rec = analytics.recovery(store, {"days": 7, "end_date": end_iso}, end)
    tr = analytics.trends(store, {"granularity": "week", "periods": 4}, end)
    workouts_resp = analytics.list_workouts(
        store,
        {"start_date": start_iso, "end_date": end_iso, "limit": 100},
        end,
    )
    week_workouts = workouts_resp.get("workouts") or []
    goals = store.goal("list", None, None)

    if week_summary["days_with_data"] == 0 and not week_workouts:
        return DigestItem(
            section_id="apple_health_weekly",
            title="每周健康与训练复盘",
            subtitle=f"{start_iso} ~ {end_iso} · 暂无记录",
            status="empty",
            badge={"label": "无数据", "tone": "neutral"},
            summary=f"本周（{start_iso} 至 {end_iso}）暂无苹果健康同步记录。",
            highlights=["完成手机端数据同步后即可生成每周睡眠与训练负荷复盘。"],
            detail_view={
                "view_id": "daily_dashboard",
                "params": {"date": end_iso, "days": 7},
                "label": "打开健康看板",
            },
            ask_prompt="帮我检查苹果健康同步状态并梳理最近一周的可用数据",
            data_as_of=last_sync,
        )

    avg = week_summary.get("daily_average") or {}
    avg_sleep = avg.get("total_sleep_hours")
    avg_steps = avg.get("steps")
    sd = rec.get("sleep_debt") or {}
    debt = sd.get("sleep_debt_7d_hours")
    sleep_target = sd.get("target_sleep_hours") or analytics.DEFAULT_SLEEP_TARGET_HOURS
    acwr = tr.get("training_load_acwr") or {}

    workout_count = len(week_workouts)
    total_workout_min = int(round(sum(w["duration_sec"] for w in week_workouts) / 60))
    running_km = round(
        sum(
            w["distance_km"] or 0.0
            for w in week_workouts
            if w.get("workout_type") == "running"
        ),
        1,
    )

    enabled_goals = {
        g["goal_key"]: g["target_value"] for g in goals if g.get("enabled")
    }
    goal_notes: list[str] = []
    best_goal_pct: float | None = None
    if "weekly_workouts" in enabled_goals and enabled_goals["weekly_workouts"] > 0:
        pct = round(100.0 * workout_count / enabled_goals["weekly_workouts"], 0)
        best_goal_pct = pct
        goal_notes.append(
            f"训练次数 {workout_count}/{int(enabled_goals['weekly_workouts'])} 次（{int(pct)}%）"
        )
    if "weekly_running_km" in enabled_goals and enabled_goals["weekly_running_km"] > 0:
        pct = round(100.0 * running_km / enabled_goals["weekly_running_km"], 0)
        if best_goal_pct is None:
            best_goal_pct = pct
        goal_notes.append(
            f"周跑量 {running_km:.1f}/{enabled_goals['weekly_running_km']:.1f} km（{int(pct)}%）"
        )
    if (
        "daily_steps" in enabled_goals
        and avg_steps is not None
        and enabled_goals["daily_steps"] > 0
    ):
        pct = round(100.0 * avg_steps / enabled_goals["daily_steps"], 0)
        if best_goal_pct is None:
            best_goal_pct = pct
        goal_notes.append(f"日均步数达成 {int(pct)}%")

    metrics: list[dict[str, Any]] = []
    if avg_sleep is not None:
        metrics.append(
            {
                "label": "本周均睡",
                "value": _fmt_hours(avg_sleep),
                "tone": _tone_for_sleep(avg_sleep, sleep_target),
                "delta": f"缺觉 {debt:.1f}h" if isinstance(debt, (int, float)) else "",
            }
        )
    metrics.append(
        {
            "label": "本周训练",
            "value": f"{workout_count} 次",
            "tone": "ok" if workout_count >= 3 else "neutral",
            "delta": f"{total_workout_min} 分钟",
        }
    )
    if acwr.get("mode") == "ewma_acwr" and acwr.get("acwr") is not None:
        zone_name = acwr.get("zone") or ""
        acwr_tone = (
            "ok"
            if zone_name == "sweet_spot"
            else ("danger" if zone_name == "overload_risk" else "warn")
        )
        metrics.append(
            {
                "label": "负荷 ACWR",
                "value": f"{acwr['acwr']:.2f}",
                "tone": acwr_tone,
                "delta": _ACWR_LABELS.get(zone_name, ""),
            }
        )
    elif avg_steps is not None:
        metrics.append(
            {
                "label": "日均步数",
                "value": _fmt_steps(avg_steps),
                "tone": "ok" if avg_steps >= 8000 else "neutral",
                "delta": f"有效 {week_summary['days_with_data']} 天",
            }
        )
    if best_goal_pct is not None:
        metrics.append(
            {
                "label": "目标达成",
                "value": f"{int(best_goal_pct)}%",
                "tone": "ok" if best_goal_pct >= 80 else "warn",
                "delta": "本周进度",
            }
        )
    elif rec.get("recovery_score") is not None:
        r_score = rec["recovery_score"]
        r_band = (rec.get("readiness") or {}).get("band", "insufficient_data")
        _, r_tone = _BAND_META.get(r_band, ("", "neutral"))
        metrics.append(
            {
                "label": "周恢复度",
                "value": f"{r_score} 分",
                "tone": r_tone,
                "delta": "7日综合",
            }
        )

    highlights: list[str] = []
    if goal_notes:
        highlights.append("目标进度：" + "；".join(goal_notes[:2]))
    if acwr.get("mode") == "ewma_acwr" and acwr.get("acwr") is not None:
        zone_name = acwr.get("zone")
        if zone_name == "overload_risk":
            highlights.append("下周建议：当前负荷偏高，优先安排减量周与补觉恢复。")
        elif zone_name == "sweet_spot":
            highlights.append(
                "下周建议：负荷处于甜点区，可稳步维持训练量（增幅≤10%）。"
            )
        elif zone_name == "detraining":
            highlights.append("下周建议：近期负荷偏低，可循序增加 1–2 次有氧或力量课。")
        else:
            highlights.append("下周建议：注意拉大高强度课间隔，确保每晚睡眠充足。")
    else:
        highlights.append(
            f"近 7 天累计训练 {total_workout_min} 分钟（训练历史不足 21 天，暂不计算 ACWR）。"
        )
    if isinstance(debt, (int, float)) and debt >= 3.0:
        highlights.append(
            f"本周累计缺觉 {debt:.1f}h，建议下周每晚提前 30 分钟入睡偿还。"
        )

    raw_alerts = _extract_alerts(rec, latest_sleep=avg_sleep, sleep_target=sleep_target)
    brief_alerts = [
        {"tone": a["tone"], "text": a["text"]}
        for a in raw_alerts
        if a["tone"] in ("warn", "danger")
    ][:3]

    summary_parts = [f"覆盖 {week_summary['days_with_data']} 天"]
    if avg_sleep is not None:
        summary_parts.append(f"均睡 {avg_sleep:.1f}h")
    if isinstance(debt, (int, float)):
        summary_parts.append(f"睡眠债 {debt:.1f}h")
    summary_parts.append(f"训练 {workout_count} 次（{total_workout_min} 分钟）")
    if acwr.get("mode") == "ewma_acwr" and acwr.get("acwr") is not None:
        summary_parts.append(
            f"ACWR {acwr['acwr']:.2f}（{_ACWR_LABELS.get(acwr.get('zone', ''), '监测中')}）"
        )

    readiness_band = (rec.get("readiness") or {}).get("band", "insufficient_data")
    badge_label, badge_tone = _BAND_META.get(readiness_band, ("周报", "neutral"))
    if acwr.get("zone") == "overload_risk":
        badge_label, badge_tone = "负荷偏高", "danger"

    sparkline = _sleep_sparkline(
        week_summary["daily"], "day", "本周每日睡眠时长"
    )

    return DigestItem(
        section_id="apple_health_weekly",
        title="每周健康与训练复盘",
        subtitle=f"{start_iso} ~ {end_iso}",
        status="ok",
        badge={"label": badge_label, "tone": badge_tone},
        summary="，".join(summary_parts) + "。",
        metrics=metrics[:4],
        highlights=highlights[:3],
        alerts=brief_alerts,
        sparkline=sparkline,
        detail_view={
            "view_id": "daily_dashboard",
            "params": {"date": end_iso, "days": 7},
            "label": "查看周度看板",
        },
        ask_prompt=f"复盘 {start_iso} 到 {end_iso} 这周的睡眠债务、训练负荷与健身目标达成情况，并给下周建议",
        data_as_of=last_sync or end_iso,
        facts=_digest_facts(request, end_iso, sd, rec["baseline_zscores"], acwr),
    )


def render_daily_dashboard(
    store,
    params: dict[str, Any],
    ctx: ViewRenderContext,
    today: date,
) -> ViewPayload:
    end = _safe_date(params.get("date") or params.get("end_date"), today)
    days = _safe_days(params.get("days"), 7, 1, 30)
    start = end - (days - 1) * ONE_DAY
    start_iso, end_iso = start.isoformat(), end.isoformat()
    last_sync = store.last_success() or ""

    sum_data = analytics.summary(
        store, {"start_date": start_iso, "end_date": end_iso}, end
    )
    rec = analytics.recovery(store, {"days": max(days, 7), "end_date": end_iso}, end)
    with store.connect() as connection:
        sleep_rows = analytics.sleep_series(connection, start, end)

    daily = sum_data.get("daily") or []
    if not daily and not sleep_rows:
        return ViewPayload(
            view_id="daily_dashboard",
            title="健康概览看板",
            subtitle=f"{start_iso} ~ {end_iso}（近 {days} 日）",
            mode="declarative",
            status="empty",
            spec={
                "blocks": [],
                "empty_message": (
                    f"{start_iso} 至 {end_iso} 暂无同步的健康数据。"
                    "请先通过坚果云 WebDAV、Webhook 或本地导入同步数据。"
                ),
                "disclaimer": "数据来自本地 Apple Health 存储，仅作个人健康记录参考，非医疗诊断。",
            },
            height_hint=220,
            max_height=480,
            interactive_params={"date": end_iso, "days": days},
            as_of=last_sync,
            fallback_markdown=f"健康概览看板（{start_iso} ~ {end_iso}）：暂无同步数据。",
            ask_prompt="帮我检查苹果健康同步状态",
        )

    latest_row = daily[-1] if daily else {}
    latest_sleep_row = sleep_rows[-1] if sleep_rows else {}
    avg = sum_data.get("daily_average") or {}
    readiness = rec.get("readiness") or {}
    score = readiness.get("score")
    band = readiness.get("band", "insufficient_data")
    band_label, band_tone = _BAND_META.get(band, ("参考中", "neutral"))
    bz = (rec.get("baseline_zscores") or {}).get("metrics") or {}
    sd = rec.get("sleep_debt") or {}
    sleep_target = sd.get("target_sleep_hours") or analytics.DEFAULT_SLEEP_TARGET_HOURS

    latest_sleep = latest_sleep_row.get("total_sleep_hours")
    if latest_sleep is None:
        latest_sleep = latest_row.get("total_sleep_hours")
    latest_steps = latest_row.get("steps")
    latest_hrv = latest_row.get("hrv_ms")
    latest_rhr = latest_row.get("resting_heart_rate")

    sleep_spark = [
        float(r["total_sleep_hours"])
        for r in daily
        if r.get("total_sleep_hours") is not None
    ]
    step_spark = [float(r["steps"]) for r in daily if r.get("steps") is not None]
    hrv_spark = [float(r["hrv_ms"]) for r in daily if r.get("hrv_ms") is not None]

    kpi_items: list[dict[str, Any]] = [
        {
            "label": "综合恢复度",
            "value": str(score) if score is not None else "—",
            "unit": "分" if score is not None else "",
            "tone": band_tone,
            "delta": band_label,
        },
        {
            "label": "昨晚睡眠" if latest_sleep is not None else f"近{days}日均睡",
            "value": f"{(latest_sleep if latest_sleep is not None else avg.get('total_sleep_hours')):.1f}"
            if (latest_sleep is not None or avg.get("total_sleep_hours") is not None)
            else "—",
            "unit": "h"
            if (latest_sleep is not None or avg.get("total_sleep_hours") is not None)
            else "",
            "tone": _tone_for_sleep(
                latest_sleep if latest_sleep is not None else avg.get("total_sleep_hours"),
                sleep_target,
            ),
            "delta": (
                f"7日债 {sd['sleep_debt_7d_hours']:.1f}h"
                if isinstance(sd.get("sleep_debt_7d_hours"), (int, float))
                else ""
            ),
            **({"sparkline": sleep_spark} if len(sleep_spark) >= 2 else {}),
        },
        {
            "label": "最近步数",
            "value": _fmt_steps(
                latest_steps if latest_steps is not None else avg.get("steps")
            ),
            "unit": "步"
            if (latest_steps is not None or avg.get("steps") is not None)
            else "",
            "tone": (
                "ok"
                if (latest_steps or 0) >= 8000
                else ("neutral" if (latest_steps or 0) >= 4000 else "warn")
            ),
            "delta": (
                f"日均 {_fmt_steps(avg.get('steps'))}"
                if avg.get("steps") is not None
                else ""
            ),
            **({"sparkline": step_spark} if len(step_spark) >= 2 else {}),
        },
    ]

    if latest_hrv is not None:
        rhr_note = f"RHR {latest_rhr:.0f}" if latest_rhr is not None else ""
        z_note = _fmt_z_delta(bz.get("ln_hrv"))
        kpi_items.append(
            {
                "label": "HRV / 心率",
                "value": f"{latest_hrv:.0f}",
                "unit": "ms",
                "tone": _tone_for_z(
                    bz["ln_hrv"]["z_score"] if "ln_hrv" in bz else None,
                    higher_better=True,
                ),
                "delta": " · ".join(p for p in (z_note, rhr_note) if p),
                **({"sparkline": hrv_spark} if len(hrv_spark) >= 2 else {}),
            }
        )
    else:
        kpi_items.append(
            {
                "label": "静息心率",
                "value": f"{latest_rhr:.0f}" if latest_rhr is not None else "—",
                "unit": "bpm" if latest_rhr is not None else "",
                "tone": _tone_for_z(
                    bz["resting_heart_rate"]["z_score"]
                    if "resting_heart_rate" in bz
                    else None,
                    higher_better=False,
                ),
                "delta": _fmt_z_delta(bz.get("resting_heart_rate")),
            }
        )

    blocks: list[dict[str, Any]] = [
        {
            "type": "kpi_grid",
            "title": "核心健康指标",
            "subtitle": f"统计区间 {start_iso} ~ {end_iso}（共 {len(daily)} 天有记录）",
            "columns": 2 if ctx.viewport == "mobile" else 4,
            "items": kpi_items,
        }
    ]

    sleep_week_start = (end - 6 * ONE_DAY).isoformat()
    sleep_chart = _sleep_stacked_bars(
        row for row in sleep_rows if row["sleep_day"] >= sleep_week_start
    )
    if sleep_chart:
        blocks.append({"type": "stacked_bars", **sleep_chart})

    # Keep the latest-night composition for hosts without the trend block.
    stage_segments: list[dict[str, Any]] = []
    if not sleep_chart and latest_sleep_row:
        for key, label, tone in (
            ("deep_hours", "深睡", "ok"),
            ("core_hours", "核心", "info"),
            ("rem_hours", "REM", "neutral"),
            ("awake_hours", "清醒", "warn"),
        ):
            val = latest_sleep_row.get(key)
            if isinstance(val, (int, float)) and val > 0:
                stage_segments.append(
                    {
                        "label": label,
                        "value": round(float(val), 2),
                        "tone": tone,
                        "display": f"{val:.1f}h",
                    }
                )
    if stage_segments:
        sleep_day_label = latest_sleep_row.get("sleep_day", end_iso)
        eff = latest_sleep_row.get("efficiency_pct")
        sub = f"{sleep_day_label} · 总睡眠 {_fmt_hours(latest_sleep_row.get('total_sleep_hours'))}"
        if isinstance(eff, (int, float)):
            sub += f" · 效率 {eff:.0f}%"
        blocks.append(
            {
                "type": "stacked_bar",
                "title": "昨晚睡眠四分期占比",
                "subtitle": sub,
                "unit": "h",
                "segments": stage_segments,
            }
        )

    # Bar + line chart: recent sleep (bar) + HRV (line) or RHR (line)
    if daily:
        labels = [row["day"][5:] for row in daily]
        sleep_vals = [
            round(float(row["total_sleep_hours"]), 2)
            if row.get("total_sleep_hours") is not None
            else None
            for row in daily
        ]
        hrv_vals = [
            round(float(row["hrv_ms"]), 1) if row.get("hrv_ms") is not None else None
            for row in daily
        ]
        rhr_vals = [
            round(float(row["resting_heart_rate"]), 1)
            if row.get("resting_heart_rate") is not None
            else None
            for row in daily
        ]
        series_list: list[dict[str, Any]] = []
        if any(v is not None for v in sleep_vals):
            series_list.append(
                {
                    "name": "睡眠时长",
                    "kind": "bar",
                    "unit": "h",
                    "tone": "info",
                    "values": sleep_vals,
                }
            )
        if any(v is not None for v in hrv_vals):
            series_list.append(
                {
                    "name": "HRV",
                    "kind": "line",
                    "unit": "ms",
                    "tone": "ok",
                    "values": hrv_vals,
                }
            )
        elif any(v is not None for v in rhr_vals):
            series_list.append(
                {
                    "name": "静息心率",
                    "kind": "line",
                    "unit": "bpm",
                    "tone": "warn",
                    "values": rhr_vals,
                }
            )
        if series_list:
            chart_block: dict[str, Any] = {
                "type": "bar_line_chart",
                "title": f"近 {days} 日睡眠与恢复趋势",
                "subtitle": "柱状为睡眠时长（h），折线为 HRV（ms）或静息心率（bpm）",
                "labels": labels,
                "series": series_list,
            }
            if len(series_list) == 1 and series_list[0]["name"] == "睡眠时长":
                chart_block["reference_band"] = {
                    "min": max(5.0, round(sleep_target - 0.5, 1)),
                    "max": round(sleep_target + 1.0, 1),
                    "label": f"建议 {sleep_target:.1f}h",
                }
            blocks.append(chart_block)

    alerts = _extract_alerts(
        rec, latest_sleep=latest_sleep, sleep_target=sleep_target
    )
    if alerts:
        blocks.append(
            {
                "type": "alert_list",
                "title": "异常提醒与行动建议",
                "items": alerts,
            }
        )

    md_lines = [
        f"### 苹果健康概览（{start_iso} ~ {end_iso}）",
        f"- 恢复度：{score} 分（{band_label}）" if score is not None else "- 恢复度：数据不足",
        f"- 最近睡眠：{_fmt_hours(latest_sleep)}（7 日均睡 {_fmt_hours(avg.get('total_sleep_hours'))}）",
        f"- 最近步数：{_fmt_steps(latest_steps)}（日均 {_fmt_steps(avg.get('steps'))}）",
    ]
    if latest_hrv is not None:
        md_lines.append(f"- HRV：{latest_hrv:.0f} ms（{_fmt_z_delta(bz.get('ln_hrv')) or '基线建立中'}）")
    if latest_rhr is not None:
        md_lines.append(f"- 静息心率：{latest_rhr:.0f} bpm")
    if alerts:
        md_lines.append(f"- 提示：{alerts[0]['text']}")

    return ViewPayload(
        view_id="daily_dashboard",
        title="健康概览看板",
        subtitle=f"{start_iso} ~ {end_iso}（近 {days} 日）",
        mode="declarative",
        status="ok",
        spec={
            "blocks": blocks,
            "disclaimer": "评分与预警基于本地 Apple Health 记录，仅供个人作息与运动参考，非医疗诊断。",
        },
        height_hint=420,
        max_height=760,
        interactive_params={"date": end_iso, "days": days},
        as_of=last_sync or end_iso,
        fallback_markdown="\n".join(md_lines),
        ask_prompt=f"结合 {start_iso} 到 {end_iso} 的健康看板数据，给我今天的恢复评估与运动建议",
    )


def render_sleep_chronobiology(
    store,
    params: dict[str, Any],
    ctx: ViewRenderContext,
    today: date,
    zone: ZoneInfo,
) -> ViewPayload:
    end = _safe_date(params.get("end_date") or params.get("date"), today)
    days = _safe_days(params.get("days"), 21, 7, 30)
    start = end - (days - 1) * ONE_DAY
    start_iso, end_iso = start.isoformat(), end.isoformat()
    last_sync = store.last_success() or ""

    with store.connect() as connection:
        sleep_rows = analytics.sleep_series(connection, start, end)
        daily_rows = analytics.series(connection, start, end)

    if not sleep_rows:
        empty_html = (
            '<div class="neko-kpi" style="text-align:center;padding:24px;">'
            '<div style="font-weight:600;margin-bottom:6px;">暂无近期睡眠节律数据</div>'
            f'<div style="color:var(--neko-text-muted);font-size:12px;">'
            f"{html.escape(start_iso)} 至 {html.escape(end_iso)} 尚未记录到睡眠会话。"
            "</div></div>"
        )
        return ViewPayload(
            view_id="sleep_chronobiology",
            title="睡眠节律时间轴",
            subtitle=f"{start_iso} ~ {end_iso}（近 {days} 晚）",
            mode="sandbox_html",
            status="empty",
            html=empty_html,
            height_hint=180,
            max_height=360,
            interactive_params={"end_date": end_iso, "days": days},
            as_of=last_sync,
            fallback_markdown=f"睡眠节律时间轴（{start_iso} ~ {end_iso}）：暂无睡眠会话数据。",
            ask_prompt="帮我检查苹果健康的睡眠记录同步情况",
        )

    rec = analytics.recovery(store, {"days": min(days, 30), "end_date": end_iso}, end)
    sd = rec.get("sleep_debt") or {}
    daily_by_day = {r["day"]: r for r in daily_rows}

    records: list[dict[str, Any]] = []
    for row in sleep_rows:
        day_str = row["sleep_day"]
        bed_m = _parse_local_minutes(row.get("bedtime_at"), zone)
        wake_m = _parse_local_minutes(row.get("wakeup_at"), zone)
        total_h = float(row.get("total_sleep_hours") or 0.0)
        # Fallback synthetic bar around 23:30 if bedtime_at/wakeup_at are absent
        if bed_m is None or wake_m is None or wake_m <= bed_m:
            bed_m = 330.0  # 23:30
            wake_m = min(1320.0, bed_m + max(total_h, 0.5) * 60.0)
            inferred = True
        else:
            inferred = False
        day_metrics = daily_by_day.get(day_str) or {}
        records.append(
            {
                "day": day_str,
                "label": day_str[5:],
                "bed_min": round(bed_m, 1),
                "wake_min": round(wake_m, 1),
                "bed_str": "估" if inferred else _fmt_clock(row.get("bedtime_at"), zone),
                "wake_str": "估" if inferred else _fmt_clock(row.get("wakeup_at"), zone),
                "total_h": round(total_h, 2),
                "deep_h": round(float(row["deep_hours"]), 2)
                if row.get("deep_hours") is not None
                else None,
                "rem_h": round(float(row["rem_hours"]), 2)
                if row.get("rem_hours") is not None
                else None,
                "eff": round(float(row["efficiency_pct"]), 1)
                if row.get("efficiency_pct") is not None
                else None,
                "hrv": round(float(day_metrics["hrv_ms"]), 1)
                if day_metrics.get("hrv_ms") is not None
                else None,
                "rhr": round(float(day_metrics["resting_heart_rate"]), 1)
                if day_metrics.get("resting_heart_rate") is not None
                else None,
            }
        )

    avg_sleep = mean(r["total_h"] for r in records)
    eff_vals = [r["eff"] for r in records if r["eff"] is not None]
    avg_eff = mean(eff_vals) if eff_vals else None
    bed_var = sd.get("bedtime_variability_min")
    debt_7d = sd.get("sleep_debt_7d_hours")

    # Timeline axis bounds in shifted minutes (0 = 18:00, 360 = 00:00, 720 = 06:00, 1080 = 12:00)
    axis_min = max(0, int(min(r["bed_min"] for r in records) // 60) * 60 - 60)
    axis_max = min(1380, int(max(r["wake_min"] for r in records) // 60 + 1) * 60 + 60)
    if axis_max - axis_min < 360:
        axis_min, axis_max = 180, 900  # 21:00 ~ 09:00

    # Escape </script> defensively for inline JSON embedding
    payload_json = (
        json.dumps(
            {
                "records": records,
                "axisMin": axis_min,
                "axisMax": axis_max,
                "days": days,
                "endDate": end_iso,
            },
            ensure_ascii=False,
        )
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )

    kpis_html = (
        '<div class="neko-grid" style="margin-bottom:10px;">'
        f'<div class="neko-kpi"><div class="sc-k-lbl">区间均睡</div><div class="sc-k-val">{avg_sleep:.1f}<span class="sc-k-unit">h</span></div></div>'
        f'<div class="neko-kpi"><div class="sc-k-lbl">入睡波动</div><div class="sc-k-val">{(f"{int(round(bed_var))}m" if isinstance(bed_var, (int, float)) else "—")}</div></div>'
        f'<div class="neko-kpi"><div class="sc-k-lbl">平均效率</div><div class="sc-k-val">{(f"{avg_eff:.0f}%" if avg_eff is not None else "—")}</div></div>'
        f'<div class="neko-kpi"><div class="sc-k-lbl">7日睡眠债</div><div class="sc-k-val">{(f"{debt_7d:.1f}h" if isinstance(debt_7d, (int, float)) else "—")}</div></div>'
        "</div>"
    )

    btn_14_cls = "sc-btn is-active" if days == 14 else "sc-btn"
    btn_21_cls = "sc-btn is-active" if days == 21 else "sc-btn"

    fragment_html = f"""<style>
.sc-wrap {{ display: flex; flex-direction: column; gap: 10px; }}
.sc-head {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }}
.sc-title {{ font-size: 13px; font-weight: 600; color: var(--neko-text); }}
.sc-sub {{ font-size: 11px; color: var(--neko-text-muted); }}
.sc-actions {{ display: flex; gap: 6px; }}
.sc-btn {{
  background: var(--neko-surface); color: var(--neko-text-muted);
  border: 1px solid var(--neko-border); border-radius: 999px;
  padding: 3px 10px; font-size: 11px; cursor: pointer;
}}
.sc-btn.is-active {{ background: var(--neko-accent); color: var(--neko-bg); border-color: var(--neko-accent); }}
.sc-k-lbl {{ font-size: 11px; color: var(--neko-text-muted); }}
.sc-k-val {{ font-size: 18px; font-weight: 700; color: var(--neko-text); margin-top: 2px; }}
.sc-k-unit {{ font-size: 11px; font-weight: 500; margin-left: 2px; color: var(--neko-text-muted); }}
.sc-card {{ background: var(--neko-surface); border: 1px solid var(--neko-border); border-radius: 10px; padding: 10px; }}
.sc-card-hd {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; font-size: 12px; font-weight: 600; }}
.sc-tip {{ font-size: 11px; color: var(--neko-text-muted); min-height: 16px; }}
.sc-legend {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 6px; font-size: 11px; color: var(--neko-text-muted); }}
.sc-dot {{ display: inline-block; width: 8px; height: 8px; border-radius: 2px; margin-right: 4px; vertical-align: middle; }}
.sc-foot {{ font-size: 11px; color: var(--neko-text-muted); }}
</style>
<div class="sc-wrap">
  <div class="sc-head">
    <div>
      <div class="sc-title">睡眠时间轴甘特图（近 {days} 晚）</div>
      <div class="sc-sub">{html.escape(start_iso)} ~ {html.escape(end_iso)} · 共 {len(records)} 晚记录</div>
    </div>
    <div class="sc-actions">
      <button type="button" class="{btn_14_cls}" data-days="14">14 晚</button>
      <button type="button" class="{btn_21_cls}" data-days="21">21 晚</button>
    </div>
  </div>
  {kpis_html}
  <div class="sc-card">
    <div class="sc-card-hd">
      <span>入睡 / 起床窗口分布</span>
      <span id="sc-gantt-tip" class="sc-tip">点击或悬停任意一晚查看明细</span>
    </div>
    <div id="sc-gantt"></div>
    <div class="sc-legend">
      <span><i class="sc-dot" style="background:var(--neko-ok)"></i>≥7.5h 充足</span>
      <span><i class="sc-dot" style="background:var(--neko-chart-3)"></i>6.5–7.5h 适中</span>
      <span><i class="sc-dot" style="background:var(--neko-warn)"></i>&lt;6.5h 偏短</span>
    </div>
  </div>
  <div class="sc-card">
    <div class="sc-card-hd">
      <span>恢复趋势（HRV / 静息心率）</span>
      <span id="sc-trend-tip" class="sc-tip"></span>
    </div>
    <div id="sc-trend"></div>
  </div>
  <div class="sc-foot">数据来源于本地 Apple Health 记录，仅供节律与恢复观察参考，非医疗诊断。</div>
</div>
<script>
(function() {{
  var DATA = {payload_json};
  var NS = "http://www.w3.org/2000/svg";
  function el(tag, attrs, text) {{
    var node = document.createElementNS(NS, tag);
    if (attrs) Object.keys(attrs).forEach(function(k) {{ node.setAttribute(k, String(attrs[k])); }});
    if (text !== undefined) node.textContent = text;
    return node;
  }}
  function fmtShift(m) {{
    var total = ((Math.round(m) + 18 * 60) % 1440 + 1440) % 1440;
    var hh = String(Math.floor(total / 60)).padStart(2, "0");
    var mm = String(total % 60).padStart(2, "0");
    return hh + ":" + mm;
  }}
  function barColor(h) {{
    if (h >= 7.5) return "var(--neko-ok)";
    if (h >= 6.5) return "var(--neko-chart-3)";
    return "var(--neko-warn)";
  }}
  function renderGantt() {{
    var host = document.getElementById("sc-gantt");
    var tip = document.getElementById("sc-gantt-tip");
    var rows = DATA.records;
    var rowH = 18;
    var padL = 44, padR = 38, padT = 18, padB = 10;
    var w = 480;
    var h = padT + rows.length * rowH + padB;
    var plotW = w - padL - padR;
    var span = Math.max(60, DATA.axisMax - DATA.axisMin);
    var xAt = function(m) {{ return padL + ((m - DATA.axisMin) / span) * plotW; }};
    var svg = el("svg", {{ viewBox: "0 0 " + w + " " + h, role: "img", "aria-label": "睡眠时间轴甘特图" }});
    for (var tick = Math.ceil(DATA.axisMin / 120) * 120; tick <= DATA.axisMax; tick += 120) {{
      var tx = xAt(tick);
      svg.appendChild(el("line", {{ x1: tx, y1: padT - 4, x2: tx, y2: h - padB, stroke: "var(--neko-border)", "stroke-dasharray": "3 3" }}));
      svg.appendChild(el("text", {{ x: tx, y: 11, "text-anchor": "middle", "font-size": "9.5", fill: "var(--neko-text-muted)" }}, fmtShift(tick)));
    }}
    rows.forEach(function(r, idx) {{
      var y = padT + idx * rowH;
      svg.appendChild(el("text", {{ x: padL - 6, y: y + 12, "text-anchor": "end", "font-size": "9.5", fill: "var(--neko-text-muted)" }}, r.label));
      var x1 = Math.max(padL, xAt(r.bed_min));
      var x2 = Math.min(w - padR, Math.max(x1 + 6, xAt(r.wake_min)));
      var rect = el("rect", {{
        x: x1.toFixed(1), y: (y + 3).toFixed(1),
        width: (x2 - x1).toFixed(1), height: 11, rx: 4,
        fill: barColor(r.total_h), opacity: "0.88", style: "cursor:pointer"
      }});
      var desc = r.day + " · " + r.bed_str + "–" + r.wake_str + " · 睡眠 " + r.total_h.toFixed(1) + "h"
        + (r.eff !== null ? " · 效率 " + r.eff + "%" : "")
        + (r.hrv !== null ? " · HRV " + r.hrv + "ms" : "");
      rect.addEventListener("mouseenter", function() {{ tip.textContent = desc; }});
      rect.addEventListener("click", function() {{ tip.textContent = desc; }});
      svg.appendChild(rect);
      svg.appendChild(el("text", {{ x: w - padR + 4, y: y + 12, "font-size": "9.5", fill: "var(--neko-text-muted)" }}, r.total_h.toFixed(1) + "h"));
    }});
    host.appendChild(svg);
  }}
  function renderTrend() {{
    var host = document.getElementById("sc-trend");
    var tip = document.getElementById("sc-trend-tip");
    var rows = DATA.records;
    var hasHrv = rows.some(function(r) {{ return r.hrv !== null; }});
    var hasRhr = rows.some(function(r) {{ return r.rhr !== null; }});
    var key = hasHrv ? "hrv" : (hasRhr ? "rhr" : null);
    if (!key) {{
      var empty = document.createElement("div");
      empty.className = "sc-sub";
      empty.textContent = "区间内暂无 HRV 或静息心率数据";
      host.appendChild(empty);
      return;
    }}
    var label = key === "hrv" ? "HRV (ms)" : "静息心率 (bpm)";
    var color = key === "hrv" ? "var(--neko-ok)" : "var(--neko-accent)";
    tip.textContent = label;
    var vals = rows.map(function(r) {{ return r[key]; }}).filter(function(v) {{ return v !== null; }});
    var minV = Math.min.apply(null, vals);
    var maxV = Math.max.apply(null, vals);
    var pad = (maxV - minV || 4) * 0.15;
    var yMin = Math.max(0, minV - pad), yMax = maxV + pad;
    var w = 480, h = 110, padL = 36, padR = 12, padT = 10, padB = 20;
    var plotW = w - padL - padR, plotH = h - padT - padB;
    var xAt = function(i) {{ return rows.length <= 1 ? padL + plotW / 2 : padL + (i / (rows.length - 1)) * plotW; }};
    var yAt = function(v) {{ return padT + plotH - ((v - yMin) / (yMax - yMin || 1)) * plotH; }};
    var svg = el("svg", {{ viewBox: "0 0 " + w + " " + h, role: "img", "aria-label": label }});
    [0, 0.5, 1].forEach(function(ratio) {{
      var val = yMin + ratio * (yMax - yMin);
      var y = yAt(val);
      svg.appendChild(el("line", {{ x1: padL, y1: y, x2: w - padR, y2: y, stroke: "var(--neko-border)", "stroke-dasharray": "3 3" }}));
      svg.appendChild(el("text", {{ x: padL - 5, y: y + 3, "text-anchor": "end", "font-size": "9.5", fill: "var(--neko-text-muted)" }}, Math.round(val)));
    }});
    var pts = [];
    rows.forEach(function(r, i) {{
      if (r[key] !== null) pts.push({{ x: xAt(i), y: yAt(r[key]), r: r }});
    }});
    if (pts.length >= 2) {{
      var d = pts.map(function(p, idx) {{ return (idx === 0 ? "M" : "L") + p.x.toFixed(1) + "," + p.y.toFixed(1); }}).join(" ");
      svg.appendChild(el("path", {{ d: d, fill: "none", stroke: color, "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round" }}));
    }}
    pts.forEach(function(p) {{
      var c = el("circle", {{ cx: p.x.toFixed(1), cy: p.y.toFixed(1), r: 3, fill: color, style: "cursor:pointer" }});
      c.addEventListener("mouseenter", function() {{ tip.textContent = p.r.day + " · " + label + ": " + p.r[key]; }});
      svg.appendChild(c);
    }});
    var step = Math.max(1, Math.ceil(rows.length / 6));
    rows.forEach(function(r, i) {{
      if (i % step !== 0 && i !== rows.length - 1) return;
      svg.appendChild(el("text", {{ x: xAt(i), y: h - 5, "text-anchor": "middle", "font-size": "9.5", fill: "var(--neko-text-muted)" }}, r.label));
    }});
    host.appendChild(svg);
  }}
  renderGantt();
  renderTrend();
  function notifyHeight() {{
    try {{
      var h = Math.max(document.body ? document.body.scrollHeight : 0, document.documentElement ? document.documentElement.scrollHeight : 0);
      if (window.parent && window.parent !== window) {{
        window.parent.postMessage({{ type: "neko:resize", height: h }}, "*");
      }}
    }} catch (e) {{}}
  }}
  notifyHeight();
  document.querySelectorAll(".sc-btn[data-days]").forEach(function(btn) {{
    btn.addEventListener("click", function() {{
      var d = parseInt(btn.getAttribute("data-days"), 10);
      if (window.nekoView && d) {{
        window.nekoView.requestParams({{ days: d, end_date: DATA.endDate }});
      }}
    }});
  }});
}})();
</script>"""

    md_lines = [
        f"### 睡眠节律时间轴（{start_iso} ~ {end_iso}，共 {len(records)} 晚）",
        f"- 区间均睡：{avg_sleep:.1f} 小时",
    ]
    if isinstance(bed_var, (int, float)):
        md_lines.append(f"- 入睡波动标准差：{int(round(bed_var))} 分钟")
    if avg_eff is not None:
        md_lines.append(f"- 平均睡眠效率：{avg_eff:.0f}%")
    if isinstance(debt_7d, (int, float)):
        md_lines.append(f"- 近 7 日睡眠债务：{debt_7d:.1f} 小时")

    return ViewPayload(
        view_id="sleep_chronobiology",
        title="睡眠节律时间轴",
        subtitle=f"{start_iso} ~ {end_iso}（近 {days} 晚）",
        mode="sandbox_html",
        status="ok",
        html=fragment_html,
        height_hint=min(720, 290 + len(records) * 18),
        max_height=820,
        interactive_params={"end_date": end_iso, "days": days},
        as_of=last_sync or end_iso,
        fallback_markdown="\n".join(md_lines),
        ask_prompt=f"分析我从 {start_iso} 到 {end_iso} 这 {days} 晚的睡眠时间轴与入睡规律，给出改善昼夜节律的建议",
    )
