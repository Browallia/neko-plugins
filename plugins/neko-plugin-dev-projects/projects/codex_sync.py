"""Bidirectional Codex Squad V2 state sync and native conversation hydration."""

import hashlib
import json
import logging
import os
import re
import sqlite3
from collections import OrderedDict
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from time import monotonic, time
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from pydantic import TypeAdapter

from backend.runtime.step_summary import summarize_step
from backend.safety.secret_detector import redact_secret_fields, redact_secrets

from . import activities, codex_state, host, models, store
from . import git_workspace as git
from .git_workspace import require

logger = logging.getLogger(__name__)
_NAME = TypeAdapter(models.Name)
_IMAGE = re.compile(r"<image\b[^>]*?(?:/>|>.*?</image>)", re.DOTALL | re.IGNORECASE)


def timestamp(value):
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    return redact_secrets(value) if isinstance(value, str) and value else None


def codex_home():
    return Path(os.getenv("CODEX_HOME") or "~/.codex").expanduser().resolve()


_rollout_cache = OrderedDict()
_rollout_lock = Lock()


def rollout_files(home, threads, *, active_only=False):
    # Cache discovery only. File contents, inode and offsets are still checked
    # on every read, and rotation must immediately fall back to the archive.
    threads = set(threads)
    with _rollout_lock:
        cached = {
            thread: _rollout_cache.get((home, thread, active_only)) for thread in threads
        }
    now = monotonic()
    paths = {}
    for thread, entry in cached.items():
        if entry and now < entry[0]:
            path = entry[1]
            if path.is_file() and path.resolve() == path:
                paths[thread] = path

    # A runner can create its first rollout between consecutive message reads.
    # Never cache a miss, even when the other threads were found.
    missing = threads - paths.keys()
    if not missing:
        return paths
    found = _find_rollouts(home, missing, active_only)
    if not found:
        return paths
    expires = monotonic() + 3
    with _rollout_lock:
        for thread, path in found.items():
            key = (home, thread, active_only)
            _rollout_cache[key] = (expires, path)
            _rollout_cache.move_to_end(key)
            if len(_rollout_cache) > 64:
                _rollout_cache.popitem(last=False)
    paths.update(found)
    return paths


def _find_rollouts(home, threads, active_only):
    """Scan each session tree at most once, preferring the active tree."""
    missing = set(threads)
    found = {}
    for folder in ("sessions", "archived_sessions"):
        if not missing or (active_only and folder == "archived_sessions"):
            break
        root = home / folder
        if root.is_symlink():
            continue
        for directory, _, files in os.walk(root):
            for name in files:
                if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                    continue
                # Prefer the longest suffix when IDs themselves contain hyphens.
                parts = name.removesuffix(".jsonl").split("-")
                for i in range(1, len(parts)):
                    thread = "-".join(parts[i:])
                    if thread in missing:
                        path = Path(directory) / name
                        if not path.is_symlink() and path.is_file():
                            found[thread] = max(path, found.get(thread, path))
                        break
        missing.difference_update(found)
    return found


def extract(item):
    if not isinstance(item, dict) or item.get("type") != "response_item":
        return None
    msg = item.get("payload")
    if not isinstance(msg, dict) or msg.get("type") != "message":
        return None
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return None
    if role == "assistant" and msg.get("phase") not in (None, "final_answer"):
        return None
    content = msg.get("content")
    if not isinstance(content, (str, list)):
        return None
    text = (
        content
        if isinstance(content, str)
        else "\n".join(
            part["text"]
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    )
    text = text.strip()
    if role == "user":
        if text.startswith("[Squad Notice]"):
            return None
        head, marker, body = text.partition("## My request:")
        if marker:
            text = body
        elif head.startswith(("# AGENTS.md instructions", "<environment_context>")):
            return None
        text = _IMAGE.sub("", text).strip()
    if not text:
        return None
    return (
        role,
        redact_secrets(text),
        msg.get("id") or item.get("id"),
        timestamp(item.get("timestamp")),
    )


def rollout_step(steps, item):
    """Keep only public summaries across reads, including a split call/output pair."""
    payload = item.get("payload") if isinstance(item, dict) else None
    if not isinstance(payload, dict):
        return
    kind = payload.get("type")
    call = payload.get("call_id") or payload.get("id")
    if kind in ("function_call_output", "custom_tool_call_output"):
        output = payload.get("output")
        for step in reversed(steps):
            if step["id"] == str(call) and step["pending"]:
                match = (
                    re.search(
                        r"(?:exited with code|exit code:)\s*(-?\d+)",
                        output,
                        re.IGNORECASE,
                    )
                    if isinstance(output, str)
                    else None
                )
                ok = match[1] == "0" if match else not payload.get("is_error")
                step.update(
                    pending=False,
                    ok=ok,
                    summary=f"退出码 {match[1]}"
                    if match
                    else ("完成" if ok else "失败"),
                )
                break
        return
    if kind not in (
        "function_call",
        "custom_tool_call",
        "exec_command_begin",
        "exec_command_end",
    ):
        return
    name = payload.get("name") or "exec_command"
    command = payload.get("command")
    if name in ("exec_command", "shell", "shell_command"):
        args = payload.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, RecursionError):
                args = None
        if isinstance(args, dict):
            command = args.get("cmd") or args.get("command") or command
    data = dict(id=call, command=command, name=name, exit_code=payload.get("exit_code"))
    status = (
        "done" if kind == "exec_command_end" else payload.get("status") or "running"
    )
    step = summarize_step("command" if command else "mcp", data, status=status)
    activities.record(steps, dict(step, name=name))


def read_rollout(home, path, thread, previous):
    stat = path.stat()
    key = dict(
        trace_version=1,
        thread=thread,
        file=str(path.relative_to(home)),
        inode=stat.st_ino,
    )
    meta = dict(key, size=stat.st_size, mtime=stat.st_mtime_ns)
    if all(previous.get(k) == v for k, v in meta.items()):
        return None
    offset = ordinal = 0
    steps = []
    if (
        all(previous.get(k) == v for k, v in key.items())
        and stat.st_size > previous["size"]
    ):
        offset, ordinal = previous["offset"], previous["ordinal"]
        steps = [dict(step) for step in previous.get("steps", [])]
        meta["local"] = previous.get("local", {}).copy()
    rows = []
    with path.open("rb") as stream:
        stream.seek(offset)
        while offset < stat.st_size:
            line = stream.readline(stat.st_size - offset)
            if not line:
                break
            if line.endswith(b"\n") and (
                b'"response_item"' not in line and b"exec_command_" not in line
            ):
                offset = stream.tell()
                continue
            try:
                item = json.loads(line)
            except (ValueError, RecursionError):
                if not line.endswith(b"\n"):
                    break  # Retry the partial last record on the next append.
                item = None
            offset = stream.tell()
            if message := extract(item):
                ordinal += 1
                role, text, mid, created = message
                rid = str(
                    uuid5(NAMESPACE_URL, f"codex-rollout:{thread}:{mid or ordinal}")
                )
                rows.append(
                    (
                        rid,
                        role,
                        text,
                        created or store.now(),
                        steps if role == "assistant" else [],
                    )
                )
                steps = []
            else:
                rollout_step(steps, item)
    meta.update(offset=offset, ordinal=ordinal, steps=steps)
    return meta, rows


def bindings(project, *, anchor_only=False):
    if project["anchor_provider"] == "codex" and project["anchor_thread_id"]:
        yield "", project["anchor_thread_id"]
    if anchor_only:
        return
    for slot in project["slots"]:
        if slot["provider"] == "codex" and slot["thread_id"]:
            yield slot["slot_id"], slot["thread_id"]


def import_turns(db, pid, sid, meta, rows):
    # A gateway turn already has a client UUID. Match its native echo once,
    # keeping the original key used by retries and optimistic chat bubbles.
    local = meta.setdefault("local", {})
    echoes = db.execute(
        """SELECT id, role, text FROM project_messages
        WHERE project_id=? AND slot_id=? AND mode!='rollout' AND id>? ORDER BY id""",
        (pid, sid, min(local.get("user", 0), local.get("assistant", 0))),
    ).fetchall()
    for rid, role, text, created, steps in rows:
        if sid and role == "user" and f"# Role Brief · {sid} · " in text and echoes:
            # The worker received a generated brief instead of the inbox text.
            # In particular, clean prompts cannot be matched by task content.
            continue
        echo = next(
            (
                row
                for row in echoes
                if row["role"] == role
                and row["id"] > local.get(role, 0)
                and (
                    text == row["text"]
                    or (
                        role == "user"
                        and (
                            text.startswith(
                                row["text"] + ("\n目标：" if sid else "\n项目意图：")
                            )
                            or (
                                text.startswith("> ")
                                and text.endswith("\n\n" + row["text"])
                            )
                        )
                    )
                )
            ),
            None,
        )
        if echo:
            local[role] = echo["id"]
            if steps:
                db.execute(
                    "UPDATE project_messages SET activities=? WHERE id=? AND activities='[]'",
                    (json.dumps(steps), echo["id"]),
                )
            continue
        db.execute(
            """INSERT INTO project_messages
            (project_id, slot_id, request_id, role, text, created_at, status, mode, activities)
            VALUES(?,?,?,?,?,?,'done','rollout',?)
            ON CONFLICT(project_id,slot_id,request_id,role) DO UPDATE SET activities=excluded.activities
            WHERE project_messages.activities='[]' AND excluded.activities!='[]'""",
            (pid, sid, rid, role, text, created, json.dumps(steps)),
        )


def sync(pid, *, anchor_only=False, preindexed_paths=None):
    project = store.read(pid)
    bound = dict(bindings(project, anchor_only=anchor_only))
    if not bound:
        return
    cursors = project.get("_rollouts", {})
    home = codex_home()
    paths = {}
    for sid, thread in bound.items():
        old = cursors.get(sid, {})
        path = home / old.get("file", "")
        if (
            old.get("thread") == thread
            and path.is_relative_to(home / "sessions")
            and path.is_file()
            and path.resolve() == path
        ):
            paths[thread] = path
    missing = set(bound.values()) - paths.keys()
    if missing:
        if preindexed_paths is not None:
            for t in missing:
                if t in preindexed_paths:
                    paths[t] = preindexed_paths[t]
        else:
            paths.update(rollout_files(home, missing))
    changes = {}
    for sid, thread in bound.items():
        if path := paths.get(thread):
            try:
                if batch := read_rollout(home, path, thread, cursors.get(sid, {})):
                    changes[sid] = batch
            except OSError:
                continue  # Session moved to the archive during the read.
    if not changes:
        return
    with store.database(True) as db:
        current = store.load(db, pid)
        saved = current.setdefault("_rollouts", {})
        before = db.total_changes
        threads = dict(bindings(current))
        for sid, (meta, rows) in changes.items():
            if threads.get(sid) != bound[sid] or saved.get(sid) != cursors.get(sid):
                continue
            if db.execute(
                """SELECT 1 FROM project_messages WHERE project_id=? AND slot_id=?
                          AND status IN ('queued','running') LIMIT 1""",
                (pid, sid),
            ).fetchone():
                continue
            import_turns(db, pid, sid, meta, rows)
            saved[sid] = meta
        inserted = db.total_changes > before
        if saved != cursors:
            store.save(db, current)
    return inserted


def source_dirs():
    configured = (
        (host.ctx.config.get("codex_squads_dir") or "").strip()
        if getattr(host, "ctx", None) is not None
        else ""
    )
    override = configured or os.getenv("NEKO_CODEX_SQUADS_DIR")
    paths = (
        [Path(override).expanduser()]
        if override
        else [Path.home() / ".codex/squads-v2"]
    )
    return [path.resolve() for path in paths if path.is_dir()]


def visible_slots(data):
    for slot in data.get("slots", []):
        last = (slot.get("rounds") or [{}])[-1]
        if not slot.get("retired") and last.get("stage") not in (
            "superseded",
            "retired",
        ):
            yield slot, last


def identity(value):
    name = _NAME.validate_python(value)
    require(redact_secrets(name) == name)
    return name


def source_hash(data):
    # Desktop also saves on heartbeat. Whitespace and timestamps alone must
    # not advance the Neko revision or emit another project_updated event.
    content = {
        k: data.get(k)
        for k in (
            "anchorThreadId",
            "cwd",
            "status",
            "slots",
            "activities",
            "integrations",
        )
    }
    content["state"] = {k: v for k, v in data["state"].items() if k != "updatedAt"}
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def discover(selected=None):
    dirs = source_dirs()
    records = {}
    for directory in dirs:
        paths = (
            directory.glob("*/state.json")
            if selected is None
            else (directory / identity(pid) / "state.json" for pid in selected)
        )
        for path in paths:
            if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                continue
            try:
                data = json.loads(path.read_bytes())
                data["_source_hash"] = source_hash(data)
                data["_source_dir"] = str(directory)
                state = data["state"]
                pid = identity(state["squadId"])
                if (
                    pid != path.parent.name
                    or pid in records
                    or (selected is not None and pid not in selected)
                ):
                    continue
                require(state.get("schemaVersion", 2) == 2)
                repo = git.local_directory(data["cwd"])
                thread = identity(data["anchorThreadId"])
                revision = models.Revision(
                    expected_revision=state["revision"]
                ).expected_revision
                item = dict(
                    squad_id=pid,
                    title=state["title"],
                    repo_path=str(repo),
                    repo_name=repo.name,
                    anchor_thread_id=thread,
                    revision=revision,
                    slot_count=sum(1 for _ in visible_slots(data)),
                    updated_at=timestamp(
                        data.get("updatedAt") or state.get("updatedAt")
                    )
                    or timestamp(path.stat().st_mtime * 1000),
                )
                records[pid] = (item, data)
            except (
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
                OSError,
                OverflowError,
                HTTPException,
            ):
                continue
    active = rollout_files(
        codex_home(),
        {item["anchor_thread_id"] for item, _ in records.values()},
        active_only=True,
    )
    with store.database() as db:
        known = {row[0] for row in db.execute("SELECT id FROM projects")}
    for pid, (item, data) in records.items():
        item.update(
            live_in_codex=data.get("status", "active") == "active"
            and item["anchor_thread_id"] in active,
            already_imported=pid in known,
        )
    return (str(dirs[0]) if dirs else None), sorted(
        records.values(), key=lambda pair: pair[0]["updated_at"], reverse=True
    )


_NATIVE_SOURCES = ("cli", "vscode", '{"custom":"atlas"}', '{"custom":"chatgpt"}')
_NATIVE_THREAD_LIMIT = 400


def _clean_thread_title(name, title):
    raw = (name or "").strip()
    if not raw:
        raw = (title or "").strip()
        if "## My request:" in raw:
            raw = raw.partition("## My request:")[2].strip()
        raw = _IMAGE.sub("", raw).strip()
    line = " ".join(raw.splitlines()).strip()
    return redact_secrets(line[:120]) if line else "未命名会话"


def _read_sqlite_ro(path):
    if not path.is_file() or path.is_symlink():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _pinned_thread_ids(home):
    conn = _read_sqlite_ro(home / ".codex-global-state.sqlite")
    if conn is None:
        return set()
    try:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='app-server-pinned-thread-order-v1'"
        ).fetchone()
        if not row or not row[0]:
            return set()
        data = json.loads(row[0])
        return {str(tid) for tid in data if isinstance(tid, str)} if isinstance(data, list) else set()
    except (sqlite3.Error, ValueError, TypeError):
        return set()
    finally:
        conn.close()


def _is_noise_native_thread(cwd, name, title):
    normalized = cwd.replace("\\", "/")
    if any(
        marker in normalized
        for marker in ("/squads-v2/", "/.codex/worktrees/", "/.myagent/")
    ):
        return True
    stripped_name = (name or "").strip()
    stripped_title = (title or "").strip()
    if stripped_name.startswith("[@"):
        return True
    if stripped_title.startswith("# Role Brief:"):
        return True
    return False


def discover_native_threads(
    selected=None,
    *,
    squad_records=None,
    max_age_days=14,
    limit=_NATIVE_THREAD_LIMIT,
):
    home = codex_home()
    conn = _read_sqlite_ro(home / "state_5.sqlite")
    if conn is None:
        return []
    try:
        sections = {}
        try:
            for row in conn.execute("SELECT id, name FROM thread_sections"):
                sections[str(row["id"])] = str(row["name"] or "").strip()
        except sqlite3.Error:
            sections = {}
        pinned = _pinned_thread_ids(home)
        squad_threads = set()
        if squad_records:
            for item, data in squad_records:
                squad_threads.add(item["anchor_thread_id"])
                for slot in data.get("slots", []):
                    if isinstance(slot.get("threadId"), str):
                        squad_threads.add(slot["threadId"])
        with store.database() as db:
            known_by_thread = {}
            for row in db.execute("SELECT id, document FROM projects"):
                try:
                    doc = json.loads(row[1])
                except ValueError:
                    continue
                tid = doc.get("anchor_thread_id")
                if tid:
                    known_by_thread[tid] = row[0]
        if selected is not None:
            wanted = [identity(tid) for tid in selected]
            if not wanted:
                return []
            placeholders = ",".join("?" for _ in wanted)
            rows = conn.execute(
                f"""SELECT id, cwd, title, name, preview, source, archived,
                    COALESCE(NULLIF(recency_at, 0), updated_at, created_at) AS ts,
                    thread_section_id, is_pinned
                FROM threads
                WHERE id IN ({placeholders})""",
                wanted,
            ).fetchall()
        else:
            cutoff = int(time()) - max_age_days * 86400
            placeholders = ",".join("?" for _ in _NATIVE_SOURCES)
            pinned_clause = ""
            params = list(_NATIVE_SOURCES) + [cutoff]
            if pinned:
                pin_placeholders = ",".join("?" for _ in pinned)
                pinned_clause = f" OR id IN ({pin_placeholders})"
                params.extend(sorted(pinned))
            rows = conn.execute(
                f"""SELECT id, cwd, title, name, preview, source, archived,
                    COALESCE(NULLIF(recency_at, 0), updated_at, created_at) AS ts,
                    thread_section_id, is_pinned
                FROM threads
                WHERE archived = 0
                  AND preview <> ''
                  AND attached_thread_parent_id IS NULL
                  AND source IN ({placeholders})
                  AND (COALESCE(NULLIF(recency_at, 0), updated_at, created_at) >= ?{pinned_clause})
                ORDER BY ts DESC
                LIMIT ?""",
                [*params, limit],
            ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    results = []
    for row in rows:
        try:
            tid = identity(str(row["id"]))
        except (ValueError, HTTPException):
            continue
        if selected is None and tid in squad_threads:
            continue
        cwd = str(row["cwd"] or "").strip()
        if not cwd:
            continue
        if selected is None and _is_noise_native_thread(cwd, row["name"], row["title"]):
            continue
        try:
            repo = git.local_directory(cwd)
        except HTTPException:
            continue
        ts = row["ts"]
        updated_at = (
            timestamp(int(ts) * 1000)
            if isinstance(ts, (int, float)) and ts > 0
            else store.now()
        )
        section_id = str(row["thread_section_id"] or "")
        section_name = sections.get(section_id) or None
        is_pinned = bool(row["is_pinned"]) or tid in pinned or section_name == "Pinned"
        if section_name == "Pinned":
            section_name = None
        item = dict(
            squad_id=tid,
            kind="thread",
            title=_clean_thread_title(row["name"], row["title"]),
            repo_path=str(repo),
            repo_name=repo.name,
            anchor_thread_id=tid,
            revision=1,
            slot_count=0,
            live_in_codex=not bool(row["archived"]),
            already_imported=tid in known_by_thread,
            updated_at=updated_at,
            pinned=is_pinned,
            section_name=section_name,
        )
        results.append(item)
    # Keep pinned first, and within each group newest first.
    results.sort(key=lambda item: item["updated_at"], reverse=True)
    results.sort(key=lambda item: not item["pinned"])
    return results


def candidates():
    source, records = discover()
    squad_items = []
    for item, _ in records:
        enriched = dict(item)
        enriched.setdefault("kind", "squad")
        enriched.setdefault("pinned", False)
        enriched.setdefault("section_name", None)
        squad_items.append(enriched)
    thread_items = discover_native_threads(squad_records=records)
    return redact_secret_fields(
        dict(source_dir=source, items=squad_items, threads=thread_items)
    )


def imported_state(state):
    gate = state.get("activeGate")
    if gate:
        gate = dict(
            id=gate["id"],
            title=gate["title"],
            kind=gate["kind"],
            status=gate["status"],
            question=gate["question"],
            options=[
                models.Option.model_validate(opt).model_dump()
                for opt in gate.get("options", [])
            ],
            recommended_option_id=gate.get("recommendedOptionId"),
            resolution_text=gate.get("resolutionText"),
            opened_at=timestamp(gate.get("openedAt")),
            resolved_at=timestamp(gate.get("resolvedAt")),
        )
    criteria = [
        dict(
            id=c["id"],
            text=c["text"],
            detail=c.get("detail"),
            verification_kind=c.get("verificationKind", "merge"),
            evidence=c.get("evidence"),
            verified_by=c.get("verifiedBy"),
            verified_at=timestamp(c.get("verifiedAt")),
        )
        for c in state.get("criteria", [])
    ]
    store.unique(criteria)
    blockers = [
        dict(
            id=b["id"],
            slot_id=b.get("slotId"),
            summary=b["summary"],
            created_at=timestamp(b.get("createdAt")),
        )
        for b in state.get("openBlockers", [])
    ]
    return dict(
        revision=state["revision"],
        intent=state.get("intent", ""),
        invariants=state.get("invariants", []),
        contracts=state.get("contracts", []),
        criteria=criteria,
        active_gate=gate,
        open_blockers=blockers,
    )


def _normalize_legacy_globs(patterns):
    cleaned = []
    for raw in patterns or []:
        if not isinstance(raw, str):
            continue
        pat = raw.strip().lstrip("/")
        if pat.endswith("/"):
            pat = pat.rstrip("/") + "/**"
        if (
            not pat
            or "\\" in pat
            or "\0" in pat
            or any(c in pat for c in " \t\n。；，")
        ):
            continue
        parts = pat.split("/")
        if any(p.lower() in ("", ".", "..", ".git") for p in parts):
            continue
        if redact_secrets(pat) == pat and pat not in cleaned:
            cleaned.append(pat)
    return cleaned


def imported_slot(project, data, raw, last, *, snapshot):
    sid = raw["slotId"]
    repo = raw.get("repo") or last.get("repo") or {}
    target = data.get("integrations", {}).get(raw.get("repoKey"), {})
    tree = raw.get("worktreePath")
    workspace = raw.get("workspace") or ("worktree" if tree else "shared")
    continuity = raw.get("continuity", "stateful")
    readonly = (
        True
        if workspace != "worktree" or continuity == "clean"
        else bool(raw.get("readOnly", last.get("readOnly", False)))
    )
    valid_criteria = {c["id"] for c in project["state"]["criteria"]}
    spec = models.Slot(
        slot_id=sid,
        handle=raw.get("handle"),
        task=sid,
        goal=last.get("goal") or sid,
        continuity=continuity,
        read_only=readonly,
        workspace=workspace,
        repo_path=repo.get("source") or target.get("source"),
        integration_branch=target.get("branch"),
        branch=raw.get("branch") if workspace == "worktree" and tree else None,
        worktree_path=tree if workspace == "worktree" else None,
        model=raw.get("model"),
        touches=_normalize_legacy_globs(last.get("touches", raw.get("touches", []))),
        forbid=_normalize_legacy_globs(last.get("forbid", raw.get("forbid", []))),
        criteria_ids=[
            cid for cid in last.get("criteriaIds", []) if cid in valid_criteria
        ],
        depends_on=raw.get("dependsOn", []),
        sidebar_hidden=raw.get("sidebarHidden", True),
    )
    slot = store.new_slot(project, spec, imported=True)
    receipt = last.get("result") or last.get("receipt") or {}
    stage = "integrated" if last.get("integratedAt") else last.get("stage", "quiescent")
    activity = data.get("activities", {}).get(sid)
    if stage in ("accepted", "integrated"):
        activity = "quiescent"
    elif stage in ("blocked", "escalated", "waiting"):
        activity = "waiting"
    elif activity == "active" or (not activity and stage == "running"):
        activity = "running"
    slot.update(
        _source_round=last.get("round", len(raw.get("rounds", []))),
        stage=stage,
        activity=activity or "quiescent",
        receipt_status=receipt.get("status"),
        receipt_summary=receipt.get("summary", ""),
        verification=receipt.get("verification") or [],
        assumptions=receipt.get("unrequestedAdditions")
        or receipt.get("assumptions")
        or [],
        deliverables=receipt.get("deliverables") or [],
        thread_id=identity(raw["threadId"]) if raw.get("threadId") else None,
        updated_at=timestamp(raw.get("updatedAt")) or project["updated_at"],
    )
    if workspace == "worktree":
        base = raw.get("baseSha")
        require(
            base and re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", base),
            "槽位基线无效",
        )
        slot.update(
            _base=base, _external=True, _integration_path=target.get("worktreePath")
        )
        if tree and slot["branch"]:
            if snapshot:
                slot.update(store.workspace_state(project, slot))
        else:
            slot["_workspace_error"] = True
    return slot


def imported_project(item, data, *, snapshot=True):
    pid = item["squad_id"]
    repo = item["repo_path"]
    target = next(
        (t for t in data.get("integrations", {}).values() if t.get("source") == repo),
        {},
    )
    project = dict(
        id=pid,
        slug="codex-" + pid,
        title=item["title"],
        repo_path=repo,
        repo_name=item["repo_name"],
        default_branch=target.get("baseRef", ""),
        integration_branch=target.get("branch"),
        archived_at=None if item["live_in_codex"] else item["updated_at"],
        anchor_thread_id=item["anchor_thread_id"],
        watch_level="decisions",
        origin_message_id=None,
        anchor_provider="codex",
        anchor_model="default",
        state=imported_state(data["state"]),
        slots=[],
        updated_at=item["updated_at"],
        run_state="idle",
        _source_dir=data["_source_dir"],
        _source_hash=data["_source_hash"],
        _source_revision=item["revision"],
        _source_updated=item["updated_at"],
        _source_live=item["live_in_codex"],
    )
    for raw, last in visible_slots(data):
        project["slots"].append(
            imported_slot(project, data, raw, last, snapshot=snapshot)
        )
    return redact_secret_fields(project)


@contextmanager
def export_state(project):
    """Run inside the STATE transaction, rolling back both files on failure."""
    pid = identity(project["id"])
    for directory in source_dirs():
        if project.get("_source_dir", str(directory)) != str(directory):
            continue
        path = directory / pid / "state.json"
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        try:
            original = path.read_bytes()
            data = json.loads(original)
            state = data["state"]
            require(
                state["squadId"] == pid
                and data.get("anchorThreadId") == project["anchor_thread_id"],
                "Codex 小队标识已变更",
                409,
            )
            if state["revision"] != project["_source_revision"]:
                raise HTTPException(
                    409,
                    dict(
                        message="Codex 已有新版，请同步后重试",
                        current=store.detail(store.read(pid)),
                    ),
                )
            require(source_hash(data) == project.get("_source_hash"), "Codex 状态已变更，请同步后重试", 409)
            encoded = codex_state.encode(project, data)
            with codex_state.write_pair(path, original, data, encoded):
                project.update(
                    _source_revision=project["state"]["revision"],
                    _import_revision=project["state"]["revision"],
                    _source_updated=timestamp(data["updatedAt"]),
                    _source_live=data["status"] == "active",
                    _source_hash=source_hash(data),
                    _source_dir=str(directory),
                )
                yield
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise HTTPException(409, "无法安全回写 Codex 小队状态") from exc
        return
    raise HTTPException(409, "Codex 来源不可用，无法安全回写")


def merge_slots(db, current, incoming):
    old = {s["slot_id"]: s for s in current["slots"]}
    busy = {
        row[0]
        for row in db.execute(
            "SELECT DISTINCT slot_id FROM project_messages WHERE project_id=? AND status IN ('queued','running')",
            (current["id"],),
        )
    }
    merged = []
    for slot in incoming["slots"]:
        prior = old.pop(slot["slot_id"], None)
        if prior:
            same_round = prior.get("_source_round", 0) >= slot["_source_round"]
            owned = not prior.get("_external") and prior["worktree_path"]
            if (
                owned
                or slot["slot_id"] in busy
                or (
                    same_round
                    and prior["stage"] in store.CLOSED | {"accepted"}
                    and slot["stage"] != "integrated"
                )
            ):
                merged.append(prior)
                continue
            if "_head" not in slot and all(
                prior.get(key) == slot.get(key)
                for key in (
                    "repo_path",
                    "worktree_path",
                    "branch",
                    "_base",
                    "touches",
                    "forbid",
                )
            ):
                for key in (
                    "_head",
                    "_workspace_error",
                    "dirty_count",
                    "changed_files",
                    "outside_touches",
                    "forbid_violations",
                ):
                    if key in prior:
                        slot[key] = prior[key]
        merged.append(slot)
    # Native slots and their branches are owned by Neko, not the source snapshot.
    merged.extend(
        s
        for s in old.values()
        if "_source_round" not in s
        or s["stage"] in store.CLOSED
        or s["slot_id"] in busy
    )
    return merged


def merge_project(db, current, project, source_state):
    incoming = project["_source_revision"]
    local = current["state"]["revision"]
    edited = local > current["_import_revision"]
    advanced = incoming > current["_source_revision"]
    project["slots"] = merge_slots(db, current, project)
    project["run_state"] = current["run_state"]
    for key in ("watch_level", "origin_message_id"):
        if key in current:
            project[key] = current[key]
    project["_rollouts"] = current.get("_rollouts", {})
    gate = project["state"]["active_gate"]
    previously_running = {
        (s["slot_id"], s.get("_source_round"))
        for s in current["slots"]
        if s["activity"] == "running"
    }
    active = (
        gate and gate["status"] == "open" and gate != current["state"]["active_gate"]
    ) or any(
        s["activity"] == "running"
        and s["stage"] not in store.CLOSED
        and (s["slot_id"], s.get("_source_round")) not in previously_running
        for s in project["slots"]
    )
    if current["archived_at"] and not (advanced and project["_source_live"] and active):
        project["archived_at"] = current["archived_at"]
    if not advanced or (edited and incoming <= local):
        project["state"] = current["state"].copy()
        project["title"] = current["title"]
    else:
        # The external STATE writer may omit Neko verification metadata.
        old = {c["id"]: c for c in current["state"]["criteria"]}
        for c, raw in zip(
            project["state"]["criteria"], source_state.get("criteria", []), strict=True
        ):
            prior = old.get(c["id"])
            if not prior:
                continue
            if "verificationKind" not in raw:
                c["verification_kind"] = prior["verification_kind"]
            if "evidence" not in raw and all(
                c[key] == prior[key] for key in ("verification_kind", "text", "detail")
            ):
                c["evidence"] = prior["evidence"]
    project["state"]["revision"] = max(local + 1, incoming)
    project["_import_revision"] = (
        current["_import_revision"]
        if edited and incoming <= local
        else project["state"]["revision"]
    )


def _upsert(item, data, *, explicit, automatic, live_only):
    pid = item["squad_id"]
    # Deletion and explicit resurrection take the same project lock. Avoid
    # constructing Git snapshots until after the replay and tombstone checks.
    with store.ref_lock({"id": pid}):
        with store.database() as db:
            tomb = db.execute(
                "SELECT source_revision FROM project_tombstones WHERE id=?", (pid,)
            ).fetchone()
            if live_only and not item["live_in_codex"] and not (explicit and tomb):
                return None
            if tomb and not explicit and item["revision"] <= tomb[0]:
                return None
            row = db.execute(
                "SELECT document FROM projects WHERE id=?", (pid,)
            ).fetchone()
            current = json.loads(row[0]) if row else None
        if current:
            require("_source_revision" in current, "项目标识已存在", 409)
            if item["revision"] < current["_source_revision"] or (
                item["revision"] == current["_source_revision"]
                and (
                    current.get("_source_hash") == data["_source_hash"]
                    or item["updated_at"] < current["_source_updated"]
                )
            ):
                return current, False, False
        project = imported_project(item, data, snapshot=not automatic)
        with store.database(True) as db:
            if current:
                latest = store.load(db, pid)
                if latest.get("_source_hash") != current.get("_source_hash"):
                    return latest, False, False
                merge_project(db, latest, project, data["state"])
            else:
                require(
                    not db.execute(
                        "SELECT 1 FROM projects WHERE slug=?", (project["slug"],)
                    ).fetchone(),
                    "项目标识已存在",
                    409,
                )
                project["_import_revision"] = project["state"]["revision"]
            if tomb:
                db.execute("DELETE FROM project_tombstones WHERE id=?", (pid,))
            store.save(db, project)
        return project, current is None, True


def _synchronize(body, *, automatic):
    _, records = discover(set(body.squad_ids) if body.squad_ids is not None else None)
    built = []
    threads = set()
    explicit = not automatic and body.squad_ids is not None
    live_only = body.only_live and not body.include_archived_as_archived
    for item, data in records:
        if live_only and not explicit and not item["live_in_codex"]:
            continue
        try:
            result = _upsert(
                item, data, explicit=explicit, automatic=automatic, live_only=live_only
            )
        except (
            TypeError,
            ValueError,
            KeyError,
            AttributeError,
            OverflowError,
            OSError,
            HTTPException,
        ) as exc:
            if automatic:
                logger.warning("Skipping unavailable Codex squad %s", item["squad_id"])
                continue
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(422, "Codex 小队数据无效") from exc
        if result:
            built.append(result)
            threads.update(t for _, t in bindings(result[0]))
    preindexed = rollout_files(codex_home(), threads)
    for project, created, changed in built:
        pid = project["id"]
        with store.ref_lock(project):
            try:
                hydrated = sync(pid, preindexed_paths=preindexed)
                latest = store.read(pid)
            except HTTPException as exc:
                if exc.status_code == 404:
                    continue
                raise
            if changed or hydrated:
                store.publish(latest)
        yield latest, created, bool(changed or hydrated)


def _import_native_threads(thread_ids):
    found = discover_native_threads(selected=thread_ids)
    if not found:
        return
    preindexed = rollout_files(
        codex_home(), {item["anchor_thread_id"] for item in found}
    )
    for item in found:
        tid = item["anchor_thread_id"]
        pid = tid
        with store.ref_lock({"id": pid}):
            with store.database(True) as db:
                existing = db.execute(
                    "SELECT id, document FROM projects WHERE id=?", (pid,)
                ).fetchone()
                if not existing:
                    for row in db.execute("SELECT id, document FROM projects"):
                        try:
                            doc = json.loads(row[1])
                        except ValueError:
                            continue
                        if doc.get("anchor_thread_id") == tid:
                            existing = row
                            pid = row[0]
                            break
                created = existing is None
                if existing:
                    project = json.loads(existing[1])
                    if project.get("archived_at"):
                        project["archived_at"] = None
                        project["state"]["revision"] += 1
                        store.save(db, project)
                else:
                    slug = "codex-thread-" + tid
                    require(
                        not db.execute(
                            "SELECT 1 FROM projects WHERE slug=?", (slug,)
                        ).fetchone(),
                        "项目标识已存在",
                        409,
                    )
                    project = dict(
                        id=pid,
                        slug=slug,
                        title=item["title"],
                        repo_path=item["repo_path"],
                        repo_name=item["repo_name"],
                        default_branch="",
                        integration_branch=None,
                        archived_at=None,
                        anchor_thread_id=tid,
                        watch_level="decisions",
                        origin_message_id=None,
                        anchor_provider="codex",
                        anchor_model="default",
                        state=dict(
                            revision=1,
                            intent="",
                            invariants=[],
                            contracts=[],
                            criteria=[],
                            active_gate=None,
                            open_blockers=[],
                        ),
                        slots=[],
                        updated_at=item["updated_at"],
                        run_state="idle",
                    )
                    db.execute("DELETE FROM project_tombstones WHERE id=?", (pid,))
                    store.save(db, project)
            hydrated = sync(pid, anchor_only=True, preindexed_paths=preindexed)
            latest = store.read(pid)
            if created or hydrated:
                store.publish(latest)
            yield latest, created, bool(created or hydrated)


def import_squads(body):
    items = []
    count = 0
    seen = set()
    run_squads = body.squad_ids is not None or body.thread_ids is None
    if run_squads:
        for project, created, _ in _synchronize(body, automatic=False):
            count += created
            seen.add(project["id"])
            items.append(store.summary(project))
    if body.thread_ids:
        for project, created, _ in _import_native_threads(body.thread_ids):
            if project["id"] in seen:
                continue
            count += created
            seen.add(project["id"])
            items.append(store.summary(project))
    return dict(
        imported_count=count,
        updated_count=len(items) - count,
        project_ids=[item["id"] for item in items],
        items=items,
    )


def sync_squads(squad_ids=None):
    body = models.CodexImport(squad_ids=squad_ids)
    return [p["id"] for p, _, changed in _synchronize(body, automatic=True) if changed]


_scan_lock = Lock()
_scan_key = None
_next_scan = 0
_stamps = {}


def auto_sync():
    global _scan_key, _next_scan, _stamps
    if not _scan_lock.acquire(blocking=False):
        return
    try:
        key = (
            host.ctx.data_dir,
            host.ctx.config.get("codex_squads_dir"),
            os.getenv("NEKO_CODEX_SQUADS_DIR"),
            os.getenv("HOME"),
            os.getenv("CODEX_HOME"),
        )
        now = monotonic()
        if key == _scan_key and now < _next_scan:
            return
        _next_scan = now + 1.5
        stamps = {}
        for root in source_dirs():
            for folder in root.iterdir():
                if folder.is_symlink() or not folder.is_dir():
                    continue
                path = folder / "state.json"
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    pid = identity(folder.name)
                    info = path.stat()
                    stamps[pid] = (
                        root,
                        folder.stat().st_mtime_ns,
                        info.st_mtime_ns,
                        info.st_size,
                    )
                except (ValueError, OSError, HTTPException):
                    continue
        changed = [
            pid
            for pid, stamp in stamps.items()
            if key != _scan_key or stamp != _stamps.get(pid)
        ]
        if changed:
            sync_squads(changed)
        _scan_key, _stamps = key, stamps
    except OSError:
        logger.warning("Codex squad discovery unavailable")
    finally:
        _scan_lock.release()
