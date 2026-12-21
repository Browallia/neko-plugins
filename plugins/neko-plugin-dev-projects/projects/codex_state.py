"""Translate the editable Neko fields and replace a Squad V2 state pair."""

import json
import os
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime

from fastapi import HTTPException

from backend.safety.secret_detector import redact_secrets


def millis(value):
    if not value:
        return None
    return int(round(datetime.fromisoformat(value).timestamp() * 1000))


def encode(project, data):
    state = project["state"]
    gate = state["active_gate"]
    timestamp = time.time_ns() // 1_000_000
    data.update(
        status="closed" if project["archived_at"] else "active", updatedAt=timestamp
    )
    source = data["state"]
    source.update(
        revision=state["revision"],
        updatedAt=timestamp,
        title=project["title"],
        intent=state["intent"],
        invariants=state["invariants"],
        contracts=state["contracts"],
        criteria=[
            dict(
                id=c["id"],
                text=c["text"],
                detail=c.get("detail"),
                verifiedAt=millis(c["verified_at"]),
                verifiedBy=c["verified_by"],
            )
            for c in state["criteria"]
        ],
        activeGate=dict(
            id=gate["id"],
            title=gate["title"],
            kind=gate["kind"],
            status=gate["status"],
            question=gate["question"],
            options=gate["options"],
            recommendedOptionId=gate["recommended_option_id"],
            resolutionText=gate["resolution_text"],
            openedAt=millis(gate["opened_at"]),
            resolvedAt=millis(gate["resolved_at"]),
            stateRevision=state["revision"],
        )
        if gate
        else None,
        openBlockers=[
            dict(
                id=b["id"],
                slotId=b.get("slot_id"),
                summary=b["summary"],
                createdAt=millis(b.get("created_at")),
            )
            for b in state["open_blockers"]
        ],
    )
    settled = {
        s["slot_id"]: s
        for s in project["slots"]
        if s["stage"] in ("accepted", "retired")
    }
    for raw in data.get("slots", []):
        slot = settled.get(raw["slotId"])
        rounds = raw.get("rounds", [])
        if not slot or not rounds:
            continue
        last = rounds[-1]
        if (
            "_source_round" in slot
            and last.get("round", len(rounds)) != slot["_source_round"]
        ):
            continue
        last["stage"] = slot["stage"]
        if slot["stage"] == "retired":
            raw["retired"] = True
        else:
            last.setdefault("acceptedAt", timestamp)
        for task in source.get("tasks", []):
            if task["slotId"] == raw["slotId"]:
                task["status"] = "done"
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()


def render(data):
    state = data["state"]
    lines = [
        f"# {state['title']} (rev.{state['revision']})",
        "",
        data["status"],
        "",
        "## Intent",
        state["intent"],
        "",
        "## Done Criteria",
    ]
    for c in state["criteria"]:
        mark = "x" if c["verifiedAt"] is not None or c["verifiedBy"] else " "
        lines.append(f"- [{mark}] {c['id']} · {c['text']}")
        if c.get("detail"):
            lines.append("  " + c["detail"])
    for title, key in (("Invariants", "invariants"), ("Shared Contracts", "contracts")):
        lines.extend(["", "## " + title, *("- " + s for s in state[key])])
    lines.extend(["", "## Live Task Graph"])
    tasks = {t["slotId"]: t for t in state.get("tasks", [])}
    for raw in data.get("slots", []):
        last = (raw.get("rounds") or [{}])[-1]
        task = tasks.pop(raw["slotId"], {})
        lines.append(
            f"- {raw['slotId']} · {last.get('stage', task.get('status', 'planned'))} · {last.get('goal', task.get('goal', ''))}"
        )
    for task in tasks.values():
        lines.append(f"- {task['slotId']} · {task['status']} · {task['goal']}")
    lines.extend(
        [
            "",
            "## Blockers",
            *("- " + b["summary"] for b in state["openBlockers"]),
            "",
            "## Gate",
        ]
    )
    gate = state["activeGate"]
    if gate:
        lines.extend(
            [
                f"{gate['title']} · {gate['status']}",
                gate["question"],
                gate["resolutionText"] or "",
            ]
        )
    else:
        lines.append("None")
    return redact_secrets("\n".join(lines) + "\n").encode()


def replace(path, content):
    # Stage on the destination volume with private permissions.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)


@contextmanager
def write_pair(path, original, data, encoded):
    """Replace JSON last. Undo our own replacements on file or DB failure."""
    markdown = path.with_name("STATE.md")
    if markdown.is_symlink() or (markdown.exists() and not markdown.is_file()):
        raise HTTPException(409, "小队摘要文件路径无效")
    previous = markdown.read_bytes() if markdown.exists() else None
    written = []
    try:
        for dest, old, new in (
            (markdown, previous, render(data)),
            (path, original, encoded),
        ):
            if (
                dest.is_symlink()
                or (dest.read_bytes() if dest.exists() else None) != old
            ):
                raise HTTPException(409, "小队文件已变更，请同步后重试")
            replace(dest, new)
            written.append((dest, old, new))
        yield
    except BaseException:
        for dest, old, new in reversed(written):
            if not dest.is_symlink() and dest.is_file() and dest.read_bytes() == new:
                if old is None:
                    dest.unlink()
                else:
                    replace(dest, old)
        raise
