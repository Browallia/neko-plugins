"""SQLite is authoritative. A project document contains STATE and cached slot views."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from itertools import repeat
from threading import Lock
from uuid import uuid4

from fastapi import HTTPException

from neko_plugin_sdk import READ_ONLY_TASK_MODES, redact_secret_fields, redact_secrets

from . import git_workspace as git
from . import host
from .git_workspace import require

CLOSED = {"integrated", "retired"}
SETTLED_PULSE = CLOSED | {"accepted", "superseded", "planned"}


# In this single gateway, a checkout must never base itself on a provisional
# integration ref while the SQLite compare-and-swap can still roll it back.
_ref_locks = {}


def ref_lock(project):
    return _ref_locks.setdefault(project["id"], Lock())


def now():
    return datetime.now(UTC).isoformat()


@contextmanager
def database(write=False):
    with host.database() as db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def _decode(document):
    project = json.loads(document)
    project.setdefault("watch_level", "decisions")
    project.setdefault("origin_message_id", None)
    project["state"].setdefault("tracks", [])
    for criterion in project["state"]["criteria"]:
        criterion.setdefault("verification_kind", "merge")
        criterion.setdefault("evidence", None)
    for slot in project["slots"]:
        slot.setdefault("task_mode", "review" if slot["read_only"] else "execute")
        slot.setdefault("inputs", [])
        slot.setdefault("share_node_modules", True)
    return project


def load(db, pid):
    row = db.execute("SELECT document FROM projects WHERE id=?", (pid,)).fetchone()
    require(row, "项目不存在", 404)
    return _decode(row[0])


def slot_for(project, sid):
    for slot in project["slots"]:
        if slot["slot_id"] == sid:
            return slot
    raise HTTPException(404, "槽位不存在")


def running(project):
    return project["run_state"] == "running" or any(
        s["stage"] not in CLOSED and s["activity"] == "running"
        for s in project["slots"]
    )


def _attention(state, active):
    gate = state["active_gate"]
    if gate and gate["status"] == "open":
        return "待拍板：" + gate["title"]
    if state["open_blockers"]:
        return state["open_blockers"][0]["summary"]
    for slot in active:
        # Ignore relay entries cached before the next detail refresh without Git.
        if any(
            not git.is_relay(name)
            for name in slot["outside_touches"] + slot["forbid_violations"]
        ):
            return slot["handle"] + " 有越界改动"
        if slot["stage"] == "waiting" and slot["activity"] == "waiting":
            continue  # Dependency queues do not require human intervention.
        if slot["activity"] in ("failed", "waiting"):
            reason = {"blocked": "受阻", "escalated": "已上报"}.get(slot["stage"], "等待中")
            if slot["activity"] == "failed":
                reason = "执行失败"
            receipt = (slot.get("receipt_summary") or "").strip()
            return slot["handle"] + " " + reason + (" · " + receipt[:160] if receipt else "")
    return ""


def active_slots(project):
    return [view(s) for s in project["slots"] if s["stage"] not in SETTLED_PULSE]


def summary(project):
    state = project["state"]
    active = active_slots(project)
    attention = _attention(state, active)
    gate = state["active_gate"]
    lifecycle = (
        "archived"
        if project["archived_at"]
        else "needs_you"
        if gate and gate["status"] == "open"
        else "exception"
        if attention
        else "active"
        if running(project)
        else "idle"
    )
    result = {
        k: v
        for k, v in project.items()
        if not k.startswith("_") and k not in ("state", "slots", "run_state")
    }
    result.update(
        revision=state["revision"],
        lifecycle=lifecycle,
        attention_summary=attention,
        criteria_progress=dict(
            total=len(state["criteria"]),
            verified=sum(bool(c["verified_at"]) for c in state["criteria"]),
        ),
        slot_pulse=[
            {k: s[k] for k in ("slot_id", "handle", "stage", "activity")}
            for s in active
        ],
    )
    return result


def view(slot):
    result = {k: v for k, v in slot.items() if not k.startswith("_")}
    if slot.get("_workspace_error"):
        result.update(activity="failed", receipt_summary="无法校验槽位工作区")
    return result


def detail(project):
    return redact_secret_fields(
        dict(
            summary=summary(project),
            state=project["state"],
            slots=[view(s) for s in project["slots"]],
        )
    )


def publish(project, sid=None):
    # Project transactions are committed before publishing into the host inbox.
    info = summary(project)
    project_attention(project)
    update_badge(projects())
    host.ctx.publish_event(
        "project_updated",
        dict(
            project_id=info["id"],
            slot_id=sid or None,
            revision=info["revision"],
            lifecycle=info["lifecycle"],
        ),
    )


def gate_options(gate):
    # Decision cards normalize identifiers to 24 ASCII characters. If any
    # option needs an alias, assign all by index to prevent collisions.
    options = gate["options"]
    if all(re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", o["id"]) for o in options):
        return {o["id"]: o for o in options}
    return {f"choice_{i}": o for i, o in enumerate(options)}


def needs_notification(info):
    return info["lifecycle"] == "needs_you" and info["watch_level"] != "off"


def project_attention(project):
    state = project["state"]
    pid = project["id"]
    revision = state["revision"]
    level = project["watch_level"]
    inbox = host.ctx.attention
    link = "#projects/" + pid
    gate = state["active_gate"]
    info = summary(project)
    common = dict(
        revision=revision,
        title=project["title"],
        origin_message_id=project["origin_message_id"],
        deep_link=link,
    )
    if needs_notification(info):
        options = [
            dict(
                id=key,
                label=o["label"],
                description=o.get("summary", ""),
                recommended=o["id"] == gate.get("recommended_option_id"),
            )
            for key, o in gate_options(gate).items()
        ]
        inbox.upsert(
            "gate:" + pid,
            level="decision",
            summary=info["attention_summary"],
            **common,
            decision=dict(
                title=gate["title"],
                allow_custom=False,
                question=gate["question"] or gate["title"],
                options=options
                or [
                    dict(id="approve", label="批准"),
                    dict(id="changes", label="要求修改"),
                ],
            ),
        )
    else:
        inbox.resolve("gate:" + pid, revision=revision)
    # Retire legacy inbox entries even if the project revision has not changed.
    inbox.resolve("blocked:" + pid, revision=revision)
    if (
        level == "milestones"
        and info["lifecycle"] == "idle"
        and not any(s["stage"] == "waiting" for s in info["slot_pulse"])
        and state["criteria"]
        and all(c["verified_at"] for c in state["criteria"])
    ):
        inbox.upsert(
            "completed:" + pid,
            level="followup",
            summary="验收项已全部验证",
            facts=dict(criteria=state["criteria"]),
            **common,
        )
    else:
        inbox.resolve("completed:" + pid, revision=revision)


def update_badge(items):
    host.ctx.set_nav_badge(sum(needs_notification(summary(p)) for p in items))


def save(db, project):
    project["updated_at"] = now()
    db.execute(
        """INSERT INTO projects(id, slug, document, updated_at) VALUES(?,?,?,?)
                  ON CONFLICT(id) DO UPDATE SET document=excluded.document,
                  updated_at=excluded.updated_at""",
        (
            project["id"],
            project["slug"],
            json.dumps(redact_secret_fields(project), ensure_ascii=False),
            project["updated_at"],
        ),
    )


def _project_documents(db):
    for (document,) in db.execute(
        "SELECT document FROM projects ORDER BY updated_at DESC"
    ):
        yield _decode(document)


def projects(include_archived=False):
    with database() as db:
        return [
            p
            for p in _project_documents(db)
            if include_archived or not p["archived_at"]
        ]


def desktop_sidebar():
    # A concurrent re-import must not put the same squad in both lists.
    with database() as db:
        hidden = {row[0] for row in db.execute("SELECT id FROM project_tombstones")}
        visible = []
        for project in _project_documents(db):
            if project["archived_at"]:
                hidden.add(project["id"])
            else:
                visible.append(sidebar(project))
    # A thread can occur in several squads. Human attention always wins.
    keep = {item["anchor_thread_id"] for item in visible}
    workers = set()
    for item in visible:
        for member in item["members"]:
            thread = member["thread_id"]
            if not thread:
                continue
            needs_user = {"waiting", "failed"}.intersection(
                (member["stage"], member["activity"])
            )
            if member["sidebar_hidden"] and not needs_user:
                workers.add(thread)
            else:
                keep.add(thread)
    return {
        "projects": visible,
        "hidden_ids": sorted(hidden),
        "hidden_thread_ids": sorted(workers - keep),
    }


def sidebar(project):
    info = summary(project)
    gate = project["state"]["active_gate"]
    keys = (
        "slot_id",
        "handle",
        "thread_id",
        "provider",
        "sidebar_hidden",
        "stage",
        "activity",
    )
    return dict(
        id=info["id"],
        title=info["title"],
        lifecycle=info["lifecycle"],
        anchor_thread_id=info["anchor_thread_id"],
        has_open_gate=bool(gate and gate["status"] == "open"),
        members=[
            {k: s[k] for k in keys}
            for s in map(view, project["slots"])
            if s["stage"] != "retired"
        ],
    )


def read(pid):
    with database() as db:
        return load(db, pid)


def delete(pid):
    # Serialize against checkout/merge, but never hold SQLite's writer over Git.
    with ref_lock(read(pid)):
        with database(True) as db:
            project = load(db, pid)
            require(not running(project), "项目或槽位正在运行，无法移除", 409)
            if "_source_revision" in project:
                db.execute(
                    """INSERT INTO project_tombstones(id, source_revision, deleted_at)
                       VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET
                       source_revision=max(source_revision, excluded.source_revision),
                       deleted_at=excluded.deleted_at""",
                    (
                        pid,
                        project["_source_revision"],
                        now(),
                    ),
                )
            db.execute("DELETE FROM project_messages WHERE project_id=?", (pid,))
            db.execute("DELETE FROM projects WHERE id=?", (pid,))
        project["archived_at"] = now()
        project["state"]["revision"] += 1
        publish(project)
        git.cleanup_project(project)
    return {"ok": True, "deleted_id": pid}


_reported_branches = set()


def _publish_branch(pid, coordinates):
    key = (pid, coordinates["host"], coordinates["repo"], coordinates["branch"])
    if key not in _reported_branches and host.ctx.emit_domain_event(
        "dev_projects.branch_watch_requested",
        dict(target_id="project:" + pid, intent="own_pr", **coordinates),
    ):
        _reported_branches.add(key)


def report_branches(project, slots, *, snapshot_checked=False):
    if project["archived_at"]:
        return
    for slot in slots:
        if slot["stage"] in CLOSED:
            continue
        try:
            for coordinates in git.branch_watches(
                project, slot, snapshot_checked=snapshot_checked
            ):
                # Sync and checkout run in worker threads; the SDK enqueues
                # synchronously into an asyncio.Queue owned by the gateway.
                host.loop.call_soon_threadsafe(_publish_branch, project["id"], coordinates)
        except (HTTPException, OSError, ValueError):
            # Missing origin / stale external checkout is not a sync failure.
            continue


def workspace_state(project, slot):
    if slot["workspace"] != "worktree":
        return {}
    try:
        sha, info = git.snapshot(project, slot)
        return redact_secret_fields(dict(info, _head=sha, _workspace_error=False))
    except (HTTPException, OSError, ValueError):
        return dict(_workspace_error=True)


def refresh(pid, slot_id=None):
    # Never hold the gateway's SQLite writer lock during status scans.
    project = read(pid)
    slots = [
        s for s in project["slots"]
        if (not slot_id or slot_id == s["slot_id"])
        and s["workspace"] == "worktree" and s["stage"] not in CLOSED
    ]
    if len(slots) > 1:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(workspace_state, repeat(project), slots))
    else:
        results = [workspace_state(project, s) for s in slots]
    updates = {
        s["slot_id"]: info for s, info in zip(slots, results, strict=True)
        if any(s.get(k) != v for k, v in info.items())
    }
    if updates:
        with database(True) as db:
            current = load(db, pid)
            if current["updated_at"] != project["updated_at"]:
                return detail(current)
            for sid, info in updates.items():
                slot_for(project, sid).update(info, updated_at=now())
            if any(slot_for(project, key)["stage"] != "running" for key in updates):
                project["state"]["revision"] += 1
            save(db, project)
        publish(project, slot_id)
    # A push can set a new upstream without changing any tracked file or HEAD.
    checked = [
        slot for slot, info in zip(slots, results, strict=True)
        if info.get("_workspace_error") is False
    ]
    report_branches(project, checked, snapshot_checked=True)
    return detail(project)


def check_revision(project, expected):
    if project["state"]["revision"] != expected:
        raise HTTPException(
            409, {"message": "版本已更新，请刷新后重试", "current": detail(project)}
        )


@contextmanager
def editing(pid, expected, restore=False, sid=None):
    # Codex Desktop does not share our SQLite lock. Never write its source files.
    with database(True) as db:
        project = load(db, pid)
        check_revision(project, expected)
        require(restore or not project["archived_at"], "请先恢复项目", 409)
        yield db, project
        project["state"]["revision"] += 1
        save(db, project)
    publish(project, sid)


def unique(rows):
    ids = {row["id"] for row in rows}
    require(len(ids) == len(rows), "ID 重复")
    return ids


def criteria(rows, previous=()):
    unique(rows)
    old = {c["id"]: c for c in previous}
    result = []
    for row in rows:
        prior = old.get(row["id"])
        result.append(
            prior
            if prior and all(prior[k] == v for k, v in row.items())
            else dict(row, verified_at=None, verified_by=None)
        )
    return result


def create(body):
    fields = redact_secret_fields(body.model_dump())
    pid = "proj-" + uuid4().hex[:12]
    slug = (
        body.slug
        or re.sub("[^a-z0-9]+", "-", fields["title"].lower())[:64].strip("-")
        or pid
    )
    require(redact_secrets(slug) == slug)
    integration = "neko/proj/" + slug
    state = dict(
        revision=1,
        intent=fields["intent"],
        invariants=fields["invariants"],
        contracts=fields["contracts"],
        criteria=criteria(fields["criteria"]),
        tracks=[],
        active_gate=None,
        open_blockers=[],
    )
    with ExitStack() as cleanup:
        repo, branch = git.create(
            body.repo_path, body.default_branch, integration, cleanup
        )
        with database(True) as db:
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
                title=fields["title"],
                repo_path=str(repo),
                repo_name=repo.name,
                default_branch=branch,
                integration_branch=integration if branch else None,
                archived_at=None,
                watch_level=fields["watch_level"],
                origin_message_id=fields["origin_message_id"],
                anchor_provider=fields["anchor_provider"],
                anchor_model=fields["anchor_model"],
                anchor_thread_id=fields["anchor_thread_id"],
                run_state="idle",
                state=state,
                slots=[],
            )
            save(db, project)
        cleanup.pop_all()
    publish(project)
    return detail(project)


def verify(state, ids, actor):
    require(set(ids) <= unique(state["criteria"]), "验收项不存在")
    for c in state["criteria"]:
        if c["id"] in ids:
            c.update(verified_by=actor, verified_at=now())


def patch_state(project, patch):
    state = project["state"]
    data = redact_secret_fields(patch.model_dump(include=patch.model_fields_set))
    require(
        all(v is not None or k == "active_gate" for k, v in data.items()),
        "字段不能为空",
    )
    if "title" in data:
        project["title"] = data.pop("title")
    if "criteria" in data:
        # A text-only edit must not downgrade a manual/E2E check to merge.
        previous = {c["id"]: c for c in state["criteria"]}
        for row, spec in zip(data["criteria"], patch.criteria, strict=True):
            prior = previous.get(row["id"])
            if prior and "verification_kind" not in spec.model_fields_set:
                row["verification_kind"] = prior["verification_kind"]
            if (
                prior
                and "evidence" not in spec.model_fields_set
                and all(
                    row[k] == prior[k] for k in ("text", "detail", "verification_kind")
                )
            ):
                row["evidence"] = prior["evidence"]
        data["criteria"] = criteria(data["criteria"], state["criteria"])
        for slot in project["slots"]:
            if slot["stage"] not in CLOSED:
                require(
                    set(slot["criteria_ids"]) <= unique(data["criteria"]),
                    "槽位仍绑定该验收项",
                )
    if gate := data.get("active_gate"):
        options = unique(gate["options"])
        require(gate["recommended_option_id"] in options | {None}, "推荐选项不存在")
        gate["opened_at"] = gate["opened_at"] or now()
    if "open_blockers" in data:
        unique(data["open_blockers"])
        for b in data["open_blockers"]:
            b["created_at"] = b["created_at"] or now()
    if "tracks" in data:
        ids = unique(data["tracks"])
        for t in data["tracks"]:
            deps = set(t.get("depends_on") or ())
            require(t["id"] not in deps, "路线不能依赖自身")
            require(deps <= ids, "路线依赖不存在")
    state.update(data)


def watch(pid, body):
    with editing(pid, body.expected_revision) as (_, project):
        project["watch_level"] = body.watch_level
        if project["origin_message_id"] is None and body.origin_message_id is not None:
            project["origin_message_id"] = body.origin_message_id
    return summary(project)


def update(pid, body):
    with editing(pid, body.expected_revision, body.archive is False) as (
        db,
        p,
    ):
        state = p["state"]
        if body.patch:
            patch_state(p, body.patch)
        if resolution := body.resolve_gate:
            gate = state["active_gate"]
            require(
                gate and gate["status"] == "open" and gate["id"] == resolution.id,
                "当前没有对应的待决事项",
                409,
            )
            labels = {o["id"]: o["label"] for o in gate["options"]}
            require(
                resolution.option_id is None or resolution.option_id in labels,
                "选项不存在",
            )
            gate.update(
                status=resolution.status,
                resolved_at=now(),
                resolution_text=redact_secrets(
                    resolution.resolution_text or labels.get(resolution.option_id, "")
                ),
            )
        verify(state, body.verify_criteria, "user")
        require(
            not set(body.accept_slots).intersection(body.retire_slots),
            "不能同时接收和退役同一槽位",
        )
        for ids, stage in (
            (body.accept_slots, "accepted"),
            (body.retire_slots, "retired"),
        ):
            for sid in ids:
                slot = slot_for(p, sid)
                require(
                    slot["activity"] != "running" and slot["stage"] not in CLOSED,
                    "无法修改运行中或已关闭的槽位",
                    409,
                )
                if stage == "retired":
                    db.execute(
                        """UPDATE project_messages SET status='failed'
                        WHERE project_id=? AND slot_id=? AND status='queued'""",
                        (pid, sid),
                    )
                else:
                    require(slot["stage"] != "waiting", "槽位尚未执行", 409)
                slot.update(stage=stage, activity="quiescent", updated_at=now())
        if body.archive is not None:
            p["archived_at"] = now() if body.archive else None
    return detail(p)


def new_slot(project, spec, *, imported=False):
    sid = spec.slot_id
    require(
        redact_secrets(sid) == sid
        and not any(s["slot_id"].lower() == sid.lower() for s in project["slots"]),
        "槽位标识无效或已存在",
        409,
    )
    readonly = spec.continuity == "clean" or spec.read_only is True
    require(
        not readonly or spec.task_mode in READ_ONLY_TASK_MODES,
        "只读槽位须使用 review 或 design 模式",
    )
    readonly = readonly or spec.task_mode in READ_ONLY_TASK_MODES
    workspace = spec.workspace or "worktree"
    require(readonly or workspace == "worktree", "写槽位必须使用独立工作树")
    require(
        spec.continuity != "clean" or spec.read_only is not False, "clean 槽位必须只读"
    )
    require(
        set(spec.criteria_ids) <= unique(project["state"]["criteria"]), "验收项不存在"
    )
    for pattern in spec.touches + spec.forbid:
        git.validate_path(pattern)
        require(redact_secrets(pattern) == pattern)
    data = spec.model_dump(exclude={"task", "fresh_session", "depends_on"})
    data.update(
        read_only=readonly,
        workspace=workspace,
        handle=spec.handle or sid,
        goal=spec.goal or spec.task,
        **(
            dict(provider="codex", model=spec.model or "default")
            if imported
            else host.ctx.runtime.resolve_route(
                spec.task_mode,
                spec.provider,
                spec.model,
                spec.effort,
                fallback=(project["anchor_provider"], project["anchor_model"]),
            )
        ),
        verification=[],
        assumptions=[],
        deliverables=[],
        _depends=spec.depends_on,
        stage="running",
        activity="running",
        receipt_status=None,
        receipt_summary="",
        thread_id=None,
        repo_path=str(git.local_directory(spec.repo_path or project["repo_path"])),
        integration_branch=spec.integration_branch or project["integration_branch"],
        dirty_count=0,
        changed_files=[],
        outside_touches=[],
        forbid_violations=[],
        updated_at=now(),
    )
    require(not spec.branch or spec.worktree_path, "指定槽位分支时必须提供工作树")
    require(
        not spec.worktree_path or workspace == "worktree", "仅工作树槽位可以接管工作树"
    )
    for name in (spec.branch, spec.integration_branch, spec.worktree_path):
        require(not name or redact_secrets(name) == name)
    return redact_secret_fields(data)


def ready_slot(project, sid):
    slot = slot_for(project, sid)
    require(
        slot["stage"] not in CLOSED and slot["activity"] == "quiescent",
        "槽位尚未就绪或已关闭",
        409,
    )
    return slot


def integrate(pid, sid, body):
    project = read(pid)
    check_revision(project, body.expected_revision)
    require(not project["archived_at"], "请先恢复项目", 409)
    with ref_lock(project), ExitStack() as cleanup:
        project = read(pid)
        check_revision(project, body.expected_revision)
        slot = ready_slot(project, sid)
        ids = {
            c["id"]
            for c in project["state"]["criteria"]
            if c["id"] in slot["criteria_ids"] and c["verification_kind"] == "merge"
        }
        ids.update(body.verify_criteria)
        require(set(ids) <= unique(project["state"]["criteria"]), "验收项不存在")
        plan = git.plan_merge(project, slot)
        if plan.sha != slot.get("_head"):
            current = refresh(pid, sid)
            raise HTTPException(
                409, {"message": "版本已更新，请刷新后重试", "current": current}
            )
        git.integrate(project, slot, plan, cleanup)
        with editing(pid, body.expected_revision, sid=sid) as (_, project):
            slot = ready_slot(project, sid)
            verify(project["state"], ids, sid)
            for criterion in project["state"]["criteria"]:
                if (
                    criterion["id"] in ids
                    and criterion["verification_kind"] == "merge"
                    and not criterion["evidence"]
                ):
                    criterion["evidence"] = plan.commit
            slot.update(
                plan.info,
                stage="integrated",
                activity="quiescent",
                _workspace_error=False,
                updated_at=now(),
            )
        cleanup.pop_all()
    return dict(
        integrated_commit=plan.commit,
        changed_files=redact_secret_fields(plan.files),
        project=detail(project),
    )
