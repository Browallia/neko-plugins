"""The public tool trace excludes runner arguments, previews and raw outputs."""

from backend.safety.secret_detector import redact_secret_fields


def record(activities, step):
    kind = step.get("kind") or "tool"
    key = str(step.get("item_id") or step.get("id") or f"{kind}-{len(activities) + 1}")
    status = step.get("status", "done")
    pending = status in ("pending", "running", "in_progress")
    activity = redact_secret_fields(
        dict(
            id=key,
            kind=kind,
            name=step.get("name") or kind,
            title=step.get("title") or kind,
            summary=step.get("summary") or "",
            ok=None if pending else status not in ("failed", "error"),
            pending=pending,
        )
    )
    for index, prior in enumerate(activities):
        if prior["id"] == key:
            activities[index] = activity
            return
    activities.append(activity)
