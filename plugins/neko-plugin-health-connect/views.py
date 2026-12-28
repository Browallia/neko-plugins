"""Declarative 7-day sleep stacked-bars dashboard and read-only digest builders."""

from __future__ import annotations

from datetime import date, datetime
from math import isfinite
from typing import Any

import neko_plugin_sdk
from neko_plugin_sdk import (
    DigestFact,
    DigestItem,
    DigestRequest,
    ViewPayload,
    ViewRenderContext,
)

from . import analytics
from .db import HealthStore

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
    "insufficient_data": "样本不足",
}

_SLEEP_STAGE_SERIES = (
    ("deep_hours", "深睡", "deep"),
    ("core_hours", "浅睡", "mid"),
    ("rem_hours", "快速眼动", "accent"),
    ("awake_hours", "清醒", "warn"),
)


def _sleep_stacked_bars(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if "stacked_bars" not in getattr(neko_plugin_sdk, "VIEW_DECLARATIVE_BLOCKS", ()):
        return None
    items = []
    for row in rows:
        total = row.get("total_sleep_hours")
        if total is None or not isfinite(total):
            continue
        stages = {
            key: float(val)
            for key, _, _ in _SLEEP_STAGE_SERIES
            if (val := row.get(key)) is not None and isfinite(float(val))
        }
        detail_meta = []
        for k, lbl in (("bedtime_at", "入睡"), ("wakeup_at", "醒来")):
            if stamp := row.get(k):
                try:
                    detail_meta.append({"label": lbl, "value": datetime.fromisoformat(stamp).strftime("%H:%M")})
                except ValueError:
                    pass
        if (eff := row.get("efficiency_pct")) is not None:
            detail_meta.append({"label": "睡眠效率", "value": f"{eff:.1f}%"})
        item: dict[str, Any] = {
            "date": row["sleep_day"],
            "total": round(float(total), 2),
            "segments": {key: stages.get(key, 0.0) for key, _, _ in _SLEEP_STAGE_SERIES},
        }
        if detail_meta:
            item["detail"] = {"meta": detail_meta}
        items.append(item)
    if not items:
        return None
    return {
        "type": "stacked_bars",
        "title": "近 7 日睡眠四段分期（小时）",
        "unit": "小时",
        "series": [
            {"key": key, "label": label, "tone": tone}
            for key, label, tone in _SLEEP_STAGE_SERIES
        ],
        "items": items[-7:],
    }


def render_daily_dashboard(
    store: HealthStore,
    params: dict[str, Any],
    render_ctx: ViewRenderContext,
    *,
    tz_name: str = "Asia/Shanghai",
) -> ViewPayload:
    days = int(params.get("days") or 7)
    end_date = params.get("date") if isinstance(params.get("date"), str) else None
    rec = analytics.recovery(store, tz_name=tz_name, days=max(1, min(30, days)), end_date=end_date)
    score = rec["recovery_score"]
    band_label, band_tone = _BAND_META.get(rec["band"], ("数据不足", "neutral"))
    latest_m = rec["latest_metric"]
    latest_s = rec["latest_sleep"]
    acwr_info = rec["acwr"]

    if not latest_m and not latest_s:
        return ViewPayload(
            view_id="daily_dashboard",
            title="安卓 / 小米健康看板",
            subtitle="等待同步 Health Connect 或导入小米健康记录",
            mode="declarative",
            spec={"blocks": [{"type": "text", "content": "暂无健康数据。请配置坚果云 WebDAV、Webhook 或导入小米隐私中心 CSV/ZIP。"}]},
            status="empty",
            fallback_markdown="暂无安卓/小米健康记录。",
        )

    blocks: list[dict[str, Any]] = [
        {
            "type": "kpi_grid",
            "items": [
                {
                    "label": "恢复度评分",
                    "value": f"{score}" if score is not None else "—",
                    "unit": "分" if score is not None else "",
                    "tone": band_tone,
                    "note": band_label,
                },
                {
                    "label": "最近睡眠",
                    "value": f"{latest_s['total_sleep_hours']:.1f}h" if latest_s.get("total_sleep_hours") is not None else "—",
                    "note": f"深睡 {latest_s['deep_hours']:.1f}h" if latest_s.get("deep_hours") is not None else "",
                },
                {
                    "label": "静息心率",
                    "value": f"{latest_m['resting_heart_rate']:.0f}" if latest_m.get("resting_heart_rate") is not None else "—",
                    "unit": "bpm" if latest_m.get("resting_heart_rate") is not None else "",
                },
                {
                    "label": "训练负荷 ACWR",
                    "value": f"{acwr_info['acwr']:.2f}" if acwr_info.get("acwr") is not None else "—",
                    "note": _ACWR_LABELS.get(acwr_info["band"], ""),
                },
            ],
        }
    ]
    if sleep_bars := _sleep_stacked_bars(rec["recent_sleep"]):
        blocks.append(sleep_bars)
    if rec["alerts"]:
        blocks.append(
            {
                "type": "alerts",
                "items": [{"tone": "warn", "text": msg} for msg in rec["alerts"]],
            }
        )

    fallback = (
        f"恢复度：{score if score is not None else '—'}（{band_label}）｜"
        f"睡眠：{latest_s.get('total_sleep_hours', '—')}h｜"
        f"静息心率：{latest_m.get('resting_heart_rate', '—')} bpm｜"
        f"ACWR：{acwr_info.get('acwr', '—')}"
    )
    return ViewPayload(
        view_id="daily_dashboard",
        title="安卓 / 小米健康恢复看板",
        subtitle=f"截至 {rec['as_of']} · 30 日基线 Z-score",
        mode="declarative",
        spec={"blocks": blocks},
        as_of=rec["as_of"],
        fallback_markdown=fallback,
        status="ok",
        ask_prompt="结合我最近 7 天的睡眠分期、静息心率和 ACWR 负荷，给我今天的作息与运动建议。",
    )


def build_digest(
    store: HealthStore,
    request: DigestRequest,
    *,
    tz_name: str = "Asia/Shanghai",
) -> DigestItem:
    """Strictly read-only local SQLite digest builder (no network I/O)."""
    scope = request.scope
    end_date = request.end_date or date.today().isoformat()
    days = 7 if scope in ("weekly", "dreaming") else 1
    rec = analytics.recovery(store, tz_name=tz_name, days=7, end_date=end_date)
    summ = analytics.summary(store, tz_name=tz_name, days=days, end_date=end_date)
    latest_m = rec["latest_metric"]
    latest_s = rec["latest_sleep"]

    if not latest_m and not latest_s:
        return DigestItem(
            section_id=f"health_connect_{scope}",
            title="健康与恢复" if scope == "daily" else "每周健康与训练复盘",
            icon="heart-pulse",
            status="empty",
            summary="近期暂无安卓 / 小米健康同步数据。",
        )

    score = rec["recovery_score"]
    band_label, band_tone = _BAND_META.get(rec["band"], ("数据不足", "neutral"))
    metrics = []
    if score is not None:
        metrics.append({"label": "恢复度", "value": f"{score} 分", "tone": band_tone})
    if latest_s.get("total_sleep_hours") is not None:
        metrics.append({"label": "睡眠", "value": f"{latest_s['total_sleep_hours']:.1f}h"})
    if latest_m.get("resting_heart_rate") is not None:
        metrics.append({"label": "静息心率", "value": f"{latest_m['resting_heart_rate']:.0f} bpm"})
    if latest_m.get("steps") is not None:
        metrics.append({"label": "步数", "value": f"{int(latest_m['steps']):,}"})

    facts = []
    as_of = rec["as_of"]
    if score is not None:
        facts.append(
            DigestFact(
                fact_id=f"recovery:{as_of}",
                domain="health",
                text=f"恢复度评分 {score} 分（{band_label}）",
                kind="metric",
                tone=band_tone,
                sensitivity="personal",
                as_of=as_of,
            )
        )
    if latest_s.get("total_sleep_hours") is not None:
        facts.append(
            DigestFact(
                fact_id=f"sleep:{as_of}",
                domain="health",
                text=f"最近一晚睡眠 {latest_s['total_sleep_hours']:.1f} 小时",
                kind="metric",
                tone="info",
                sensitivity="personal",
                as_of=as_of,
            )
        )
    if summ["workout_count"]:
        facts.append(
            DigestFact(
                fact_id=f"workouts:{scope}:{end_date}",
                domain="health",
                text=f"统计周期内共完成 {summ['workout_count']} 次锻炼",
                kind="metric",
                tone="ok",
                sensitivity="personal",
                as_of=as_of,
            )
        )

    summary_parts = [f"恢复状态：{band_label}"]
    if latest_s.get("total_sleep_hours") is not None:
        summary_parts.append(f"睡眠 {latest_s['total_sleep_hours']:.1f} 小时")
    if latest_m.get("steps") is not None:
        summary_parts.append(f"步数 {int(latest_m['steps']):,}")
    if rec["acwr"]["acwr"] is not None:
        summary_parts.append(f"ACWR {rec['acwr']['acwr']:.2f}")

    return DigestItem(
        section_id=f"health_connect_{scope}",
        title="每日健康与恢复" if scope == "daily" else "每周健康与训练复盘",
        subtitle=f"截至 {rec['as_of']}",
        icon="heart-pulse",
        status="ok",
        badge={"label": band_label, "tone": band_tone},
        summary="，".join(summary_parts) + "。",
        metrics=metrics,
        alerts=[{"tone": "warn", "text": msg} for msg in rec["alerts"]],
        data_as_of=rec["as_of"],
        ask_prompt="帮我详细分析最近一周的睡眠分期和训练恢复状态。",
        facts=facts,
    )
