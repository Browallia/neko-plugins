from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")]
RequestId = Annotated[
    str,
    StringConstraints(
        to_lower=True, pattern=r"^[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}$"
    ),
]
Action = Literal["pause", "resume", "archive", "unarchive"]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ArchiveItem(Body):
    project_id: Name
    expected_revision: int = Field(ge=1)


class BatchArchive(Body):
    items: list[ArchiveItem] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def unique_projects(self):
        if len({item.project_id for item in self.items}) != len(self.items):
            raise ValueError("请勿重复选择同一项目")
        return self


class Create(Body):
    goal: Text
    request_id: RequestId = Field(default_factory=lambda: str(uuid4()))
    title: Text | None = None
    document: str = ""
    workdirs: list[Text] = Field(default_factory=list, max_length=16)


class Send(Body):
    request_id: RequestId
    text: Text


class SessionChoice(Body):
    request_id: RequestId
    query: str = Field(default="", max_length=160)
    project_id: Name | None = None
    offset: int = Field(default=0, ge=0, le=1000000)
    preview: RequestId | None = None


class FromSession(Create):
    session_id: RequestId


class Track(Body):
    title: Text
    note: str = ""
    refs: list[Text] = []
    task_ids: list[Annotated[int, Field(gt=0)]] = []


class Criterion(Body):
    text: Text
    evidence: str = ""
    verified: bool = False

    @model_validator(mode="after")
    def check_evidence(self):
        if self.verified and not self.evidence.strip():
            raise ValueError("请填写验收依据")
        return self


class ReadCodexSession(Body):
    session_id: RequestId
    before: int | None = Field(None, gt=0, lt=2**63)


class LinkCodexSession(Body):
    session_id: RequestId
    expected_revision: int = Field(ge=1)


class Update(Body):
    codex_sessions: list[RequestId] | None = Field(None, max_length=12)
    workdirs: list[Text] | None = Field(None, max_length=16)
    expected_revision: int = Field(ge=1)
    action: Action | None = None
    title: Text | None = None
    goal: Text | None = None
    summary: str | None = None
    announce: Literal["milestone", "coordination", "ready_for_review"] | None = None
    announcement_text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None = None
    next_step: str | None = None
    blocker: str | None = None
    document: str | None = None
    tracks: list[Track] | None = None
    criteria: list[Criterion] | None = None

    @model_validator(mode="after")
    def check_announcement(self):
        if self.announcement_text and not self.announce:
            raise ValueError("请指定提醒类型")
        return self

    def changes(self):
        return self.model_dump(
            exclude={"expected_revision", "action", "announce", "announcement_text"}, exclude_none=True
        )


class DeliveryItem(Body):
    id: int = Field(gt=0)
    attempt: int = Field(gt=0)
    status: Text


class Delivery(Body):
    delivery_id: RequestId
    kind: Text
    summary: str
    items: list[DeliveryItem]
    instruction: str | None = None


class ExternalUrls(Body):
    urls: list[Text] = Field(min_length=1, max_length=20)


class WatchExternal(ExternalUrls):
    mode: Literal["once", "continuous"] | None = None
    when: Literal["activity", "merged"] | None = None


class OwnerModel(Body):
    effort: str | None = Field(default=None, min_length=1, max_length=32)
    provider: str = Field(min_length=1, max_length=80)
    model: str = Field(min_length=1, max_length=1024)


class OwnerRouteChange(Body):
    expected_revision: int = Field(ge=0)
    route: OwnerModel | None
