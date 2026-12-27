"""A bounded projection for persisted chat cards, not a copy of the project."""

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


def progress(project):
    def excerpt(field, limit):
        text = redact_secrets(project[field])
        for path in sorted(project.get("workdirs", []), key=len, reverse=True):
            text = text.replace(path, "项目目录")
        text = " ".join(text.split())
        return text if len(text) <= limit else text[: limit - 1] + "…"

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
