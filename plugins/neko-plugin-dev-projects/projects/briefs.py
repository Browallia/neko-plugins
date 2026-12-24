"""Project-only instructions and structured worker receipts."""

import json
import re

from backend.runtime import closeout

from . import store

_DELIVERY = """## Delivery
Return status: done | blocked | escalate and summary, then ## Verification (commands and results),
## Unrequested Additions & Decisions (None if empty), and optional ## Deliverables
(- [report] label | target). Only claim checks you ran."""
_ESCALATE = """## Anti-Bypass & Escalation
Never mask missing upstream artifacts, dependency failures or contract mismatches with .patch
files, node_modules edits, copied sources, unrequested dual-tracks or test doubles.
Stop and return status: escalate | blocked with the blocker and evidence."""
_REVIEW = """## Independent review
Read only. Report blocking defects only, with evidence. On recheck verify only previously
reported blockers. Do not expand scope or modify files."""


def directive(project):
    if project["archived_at"]:
        return "Reset previous squad instructions. This project is archived. Do not route work to its slots."
    routes = [
        f"@{s['handle']} → slot_id={s['slot_id']} ({s['stage']})"
        for s in store.active_slots(project)
    ]
    return (
        f"[Standing Squad] squadId={project['id']} · rev.{project['state']['revision']}\n"
        "Reuse this squad and route follow-ups to its active slots. Respect workspace boundaries, "
        "verify evidence, and stop for unresolved gates.\n" + "\n".join(routes)
    ).strip()


def by_thread(thread):
    archived = None
    for p in store.projects(include_archived=True):
        if p["anchor_thread_id"] == thread:
            result = dict(
                role="anchor",
                project_id=p["id"],
                revision=p["state"]["revision"],
                directive=directive(p),
            )
            if not p["archived_at"]:
                return result
            archived = archived or result
        elif any(s["thread_id"] == thread for s in p["slots"]):
            return dict(
                role="worker",
                project_id=p["id"],
                revision=p["state"]["revision"],
                directive="",
            )
    return archived or dict(
        role="standalone", project_id=None, revision=None, directive=""
    )


def role_brief(project, slot, task):
    state = project["state"]
    header = f"# Role Brief · {slot['slot_id']} · {slot['task_mode']} · rev.{state['revision']}"
    clean = slot["continuity"] == "clean"
    if (
        not clean
        and slot["thread_id"]
        and slot.get("_brief_revision") == state["revision"]
    ):
        return "\n".join(
            (
                header,
                "Continue under the unchanged contract.",
                task,
                _ESCALATE,
                _DELIVERY,
            )
        )

    criteria = [
        {k: c.get(k) for k in ("id", "text", "detail", "verification_kind")}
        for c in state["criteria"]
        if c["id"] in slot["criteria_ids"] or (clean and not slot["criteria_ids"])
    ]
    boundaries = {
        k: slot.get(k)
        for k in ("repo_path", "worktree_path", "read_only", "touches", "forbid")
    }
    sections = [
        header,
        "## Acceptance Criteria",
        json.dumps(criteria, ensure_ascii=False),
        "## Inputs",
        *slot["inputs"],
        "## Workspace Boundaries",
        json.dumps(boundaries, ensure_ascii=False),
    ]
    if clean:
        # Allowlist only. In particular, goal defaults to the original task.
        if slot["thread_id"]:
            sections.append("Recheck round. Verify only previously reported blockers.")
        return "\n".join([*sections, _REVIEW, _DELIVERY])
    peers = [
        f"@{s['handle']} → {s['worktree_path']}"
        for s in project["slots"]
        if s["slot_id"] != slot["slot_id"]
        and s.get("worktree_path")
        and s["stage"] not in store.CLOSED
    ]
    return "\n".join(
        [
            *sections,
            "## Task",
            task,
            "## Goal",
            slot["goal"],
            "## Intent",
            state["intent"],
            "## Invariants",
            *state["invariants"],
            "## Contracts",
            *state["contracts"],
            "## Peer Read-Only Worktrees",
            *peers,
            f"share_node_modules={slot['share_node_modules']}",
            _ESCALATE,
            _DELIVERY,
        ]
    )


def prompt(project, slot, row):
    text = row["text"]
    if slot and slot["continuity"] == "clean":
        return role_brief(project, slot, "")
    quote = (
        f"\nQuoted {row['quoted_role']}: {row['quoted_text']}"
        if row["reply_to"]
        else ""
    )
    if slot:
        return role_brief(project, slot, text + quote)
    state = project["state"]
    return (
        f"{text}\n项目意图：{state['intent']}\n不变量：{state['invariants']}\n契约：{state['contracts']}"
        f"{quote}\n{directive(project)}"
    )


def _deliverable(line):
    match = re.match(r"\[(\w+)\]\s+(.+)", line)
    kind, value = match.groups() if match else ("attachment", line)
    label, *parts = map(str.strip, value.split("|", 2))
    result = dict(kind=kind, label=label)
    if parts:
        result["target"] = parts[0]
    if len(parts) > 1:
        result["detail"] = parts[1]
    return result


def parse_receipt(text):
    native, visible = closeout.extract_closeout(text)
    native = native or {}
    sections = {"verification": [], "unrequested_additions": [], "deliverables": []}
    current = None
    summary = ""
    statuses = []
    # Parse the native block independently so its fields never become Markdown
    # deliverables, even when a runner appends it to a complete receipt.
    for raw in re.sub(r"(?i)</?closeout>", "\n<closeout>\n", text).splitlines():
        line = re.sub(r"^[-*+]\s+", "", raw.strip()).replace("**", "")
        if line.lower() == "<closeout>":
            current = None
            continue
        if line.startswith("#"):
            current = line.lstrip("# ").lower()
            if current == "unrequested additions & decisions":
                current = "unrequested_additions"
            continue
        key, sep, value = line.partition(":")
        key, value = key.lower().strip(), value.strip()
        if sep and key == "status":
            statuses.append(value.lower())
        elif sep and key == "summary":
            summary = value
        elif sep and key in sections:
            current = key
            if value:
                sections[key].append(value)
        elif sep and key in (
            "answer",
            "did",
            "verified",
            "artifacts",
            "next",
            "risk",
            "pitfalls",
        ):
            current = None
        elif current in sections and line and not line.startswith(("<", "```")):
            sections[current].append(line)
    statuses.append(native.get("status", "done"))
    status = (
        "escalate"
        if "escalate" in statuses
        else "blocked"
        if any(s != "done" for s in statuses)
        else "done"
    )
    verification = sections["verification"] or native.get("verified", "").splitlines()
    outputs = sections["deliverables"] or native.get("artifacts", "").splitlines()
    return dict(
        receipt_status=status,
        receipt_summary=(
            summary or native.get("answer") or native.get("did") or visible
        )[:500],
        verification=verification,
        assumptions=[
            s
            for s in sections["unrequested_additions"]
            if s.lower() not in ("none", "无", "n/a")
        ],
        deliverables=[
            _deliverable(s) for s in outputs if s.lower() not in ("none", "无", "n/a")
        ],
    )
