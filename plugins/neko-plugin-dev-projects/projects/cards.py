"""A bounded projection for persisted chat cards, not a copy of the project."""

import json
import re

from neko_plugin_sdk import redact_secrets

VIEW_ID = "project_progress"
STATUS = {
    "idle": ("空闲", "neutral"),
    "running": ("进行中", "info"),
    "waiting": ("等待中", "warn"),
    "paused": ("已暂停", "neutral"),
    "archived": ("已归档", "neutral"),
    "failed": ("执行失败", "danger"),
}


def _public(project, text):
    for path in sorted(project.get("workdirs", []), key=len, reverse=True):
        text = text.replace(path, "项目目录")
    return redact_secrets(text)


def _plain(text, limit):
    # Declarative alerts are plain text. Keep link labels before clipping to the
    # character budget, or a long destination can crowd out the entire message.
    text = re.sub(r"\[([^\[\]\n]+)\]\(https?://[^)\s]+\)", r"\1", text, flags=re.I)
    text = re.sub(r"\x60([^\x60\n]+)\x60", r"\1", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def announcement(project, message):
    headline, _, detail = (message or "").partition("\n")
    if len(headline) > 64 or "://" in headline:
        headline, detail = "", message
    title = _public(project, headline.strip())
    summary = _public(project, (detail if message else project["summary"]).strip())
    return dict(source_label=_plain(_public(project, project["title"]), 80), title=title,
                summary=summary if len(summary) <= 500 else _plain(summary, 500))


def read_announcement(event):
    try:
        card = json.loads(event["summary"])
    except ValueError:
        card = None
    if not isinstance(card, dict) or not all(isinstance(card.get(k), str) for k in ("source_label", "title", "summary")):
        # Old pending deliveries contain a single plain summary.
        card = dict(source_label="", title="", summary=event["summary"][:500])
    fallback, status = {
        "milestone": ("阶段成果", "暂无需你处理"),
        "coordination": ("需要协调", "需要你协调"),
        "ready_for_review": ("可以验收", "等待验收"),
    }[event["kind"]]
    return dict(title=card["title"] or fallback, summary=card["summary"],
                facts=dict(source_label=card["source_label"], status_label=status))


def progress(project):
    def excerpt(field, limit):
        return _plain(_public(project, project[field]), limit)

    pid = project["id"]
    label, tone = STATUS[project["status"]]
    if project["status"] == "idle" and project.get("watch_status"):
        label = project["watch_status"]
    items = [{"title": "状态", "text": label, "tone": tone}]
    for field, title in (("summary", "进展"), ("next_step", "下一步")):
        if text := excerpt(field, 100):
            items.append({"title": title, "text": text, "tone": "neutral"})
    if project["blocker"].strip() and project["status"] not in ("paused", "archived"):
        items.append({"text": "有事项需要你确认", "tone": "warn"})
    if project.get("stale"):
        items.append({"text": "暂时无法读取任务，进展可能有变化。", "tone": "warn"})
    return {
        "view_id": VIEW_ID,
        "params": {"project_id": pid},
        "deep_link": f"#projects/{pid}",
        "title": excerpt("title", 40),
        "subtitle": "项目进展",
        "mode": "declarative",
        "spec": {"blocks": [{"type": "alert_list", "items": items}]},
        "as_of": project["updated_at"],
        "fallback_markdown": f"项目状态：{label}",
    }
