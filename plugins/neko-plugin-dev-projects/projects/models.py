from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")]
Prose = Annotated[str, Field(max_length=1200)]
WatchLevel = Literal["off", "decisions", "milestones"]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Criterion(Body):
    id: Text
    text: Text
    detail: Prose | None = None
    verification_kind: Literal["merge", "test", "e2e", "manual"] = "merge"
    evidence: str | None = None


class Create(Body):
    title: Text
    repo_path: Text
    slug: Name | None = None
    default_branch: str | None = None
    intent: str = ""
    invariants: list[str] = []
    contracts: list[Prose] = []
    criteria: list[Criterion] = []
    watch_level: WatchLevel = "decisions"
    origin_message_id: int | None = Field(None, gt=0)
    anchor_thread_id: Name | None = None
    anchor_provider: Text = "codex"
    anchor_model: Text = "default"


class CodexSync(Body):
    squad_ids: list[Name] | None = None


class CodexImport(CodexSync):
    only_live: bool = True
    include_archived_as_archived: bool = False
    thread_ids: list[Name] | None = None


class Option(Body):
    id: Text
    label: Text
    summary: str = ""


class Gate(Body):
    id: Text
    kind: Text
    title: Text
    question: str
    status: Literal["open"] = "open"
    recommended_option_id: Text | None = None
    options: list[Option] = []
    resolution_text: None = None
    opened_at: str | None = None
    resolved_at: None = None


class Blocker(Body):
    id: Text
    slot_id: Text | None = None
    summary: Text
    created_at: str | None = None


class Track(Body):
    id: Name
    title: Text
    status: Literal["planned", "active", "blocked", "done"] = "active"
    depends_on: list[Name] = []
    refs: list[Text] = []
    slot_ids: list[Name] = []
    note: Prose | None = None


class Patch(Body):
    title: Text | None = None
    intent: str | None = None
    invariants: list[str] | None = None
    contracts: list[Prose] | None = None
    criteria: list[Criterion] | None = None
    tracks: list[Track] | None = None
    active_gate: Gate | None = None
    open_blockers: list[Blocker] | None = None


class Resolution(Body):
    id: Text
    status: Literal["approved", "changes_requested"]
    option_id: Text | None = None
    resolution_text: str = ""


class Revision(Body):
    expected_revision: int = Field(ge=1)


class Watch(Revision):
    watch_level: WatchLevel
    origin_message_id: int | None = Field(None, gt=0)


class Update(Revision):
    patch: Patch | None = None
    resolve_gate: Resolution | None = None
    archive: bool | None = None
    accept_slots: list[Name] = []
    verify_criteria: list[Text] = []
    retire_slots: list[Name] = []


class Slot(Body):
    slot_id: Name
    handle: Text | None = None
    goal: str = ""
    task: Text = Field(max_length=1200)
    inputs: list[Text] = []
    share_node_modules: bool = True
    criteria_ids: list[Text] = []
    continuity: Literal["clean", "stateful"] = "stateful"
    read_only: bool | None = None
    task_mode: Literal["execute", "review", "design", "research"] = Field(
        default_factory=lambda values: (
            "review"
            if values.get("continuity") == "clean" or values.get("read_only")
            else "execute"
        )
    )
    effort: Text | None = None
    workspace: Literal["shared", "worktree", "scratch"] | None = None
    repo_path: Text | None = None
    integration_branch: Text | None = None
    worktree_path: Text | None = None
    branch: Text | None = None
    touches: list[Text] = []
    forbid: list[Text] = []
    depends_on: list[Name] = []
    provider: Text | None = None
    model: Text | None = None
    fresh_session: bool = False
    sidebar_hidden: bool = True


class Dispatch(Revision):
    slots: list[Slot] = Field(min_length=1)


class Integrate(Revision):
    verify_criteria: list[Text] = []


class ExternalUrls(Body):
    urls: list[Text] = Field(min_length=1, max_length=20)


class WatchExternal(ExternalUrls):
    intent: Literal["own_pr", "delegate", "dependency", "mention_only"] | None = None


class Send(Body):
    reply_to: int | None = Field(None, gt=0, lt=2**63)
    quoted_role: Literal["user", "assistant", "system"] | None = None
    quoted_text: str | None = None
    text: Text
    request_id: str = Field(
        pattern=r"^[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}$"
    )
    mode: Literal["queue", "steer"] | None = None
