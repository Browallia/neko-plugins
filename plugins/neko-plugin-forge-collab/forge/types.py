"""Pure data primitives and protocols for generic GitLab/GitHub collaboration."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

ForgeKind = Literal["gitlab", "github"]
WorkKind = Literal["issue", "mr"]
EventKind = Literal[
    "comment_added",
    "mr_discovered",
    "mr_updated",
    "mr_attention",
    "mr_merged",
    "peer_hold",
    "inbox_item",
]
PeerState = Literal["running", "queued", "hold", "idle", "done", "unknown"]

_GITLAB_PATH_RE = re.compile(r"^/(.+?)/-/(issues|merge_requests)/(\d+)$")
_GITHUB_PATH_RE = re.compile(r"^/([^/]+/[^/]+)/(issues|pull)/(\d+)$")
_REF_RE = re.compile(r"^(gitlab|github):([^:]+):([^:]+):(issue|mr):(\d+)$")


@dataclass(frozen=True)
class WorkRef:
    forge: ForgeKind
    host: str
    repo: str
    kind: WorkKind
    iid: int

    @property
    def key(self) -> str:
        return f"{self.forge}:{self.host}:{self.repo}:{self.kind}:{self.iid}"

    @property
    def web_url(self) -> str:
        scheme = "http" if self.host.startswith(("127.0.0.1", "localhost")) else "https"
        if self.forge == "github":
            seg = "pull" if self.kind == "mr" else "issues"
            return f"{scheme}://{self.host}/{self.repo}/{seg}/{self.iid}"
        seg = "merge_requests" if self.kind == "mr" else "issues"
        return f"{scheme}://{self.host}/{self.repo}/-/{seg}/{self.iid}"

    @classmethod
    def parse(cls, raw: str, *, default_forge: ForgeKind | None = None) -> WorkRef:
        text = (raw or "").strip()
        if not text:
            raise ValueError("外部链接不能为空")
        if match := _REF_RE.fullmatch(text):
            forge, host, repo, kind, iid = match.groups()
            return cls(forge, host.lower(), repo.strip("/"), kind, int(iid))
        parts = urlsplit(text)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"无法识别的外部链接：{text}")
        host = parts.netloc.lower()
        path = parts.path.rstrip("/")
        if match := _GITLAB_PATH_RE.fullmatch(path):
            repo, seg, iid = match.groups()
            return cls(
                "gitlab",
                host,
                repo.strip("/"),
                "mr" if seg == "merge_requests" else "issue",
                int(iid),
            )
        if match := _GITHUB_PATH_RE.fullmatch(path):
            repo, seg, iid = match.groups()
            forge: ForgeKind = (
                "github"
                if (default_forge == "github" or "github" in host or seg == "pull")
                else "gitlab"
            )
            return cls(
                forge,
                host,
                repo.strip("/"),
                "mr" if seg == "pull" else "issue",
                int(iid),
            )
        raise ValueError(f"不支持的 Issue/PR/MR 链接格式：{text}")


@dataclass(frozen=True)
class NoteItem:
    note_id: int
    author: str
    body: str
    created_at: str
    location: str = ""  # Optional diff file:line for inline code review comments.
    system: bool = False
    url: str = ""


@dataclass(frozen=True)
class ItemSnapshot:
    ref: WorkRef
    title: str
    state: str  # opened | closed | merged
    updated_at: str
    created_at: str = ""
    author: str = ""
    assignees: tuple[str, ...] = ()
    web_url: str = ""
    head_sha: str = ""
    merge_commit_sha: str = ""
    draft: bool = False
    pipeline_status: str = ""  # success | failed | running | manual | pending | ""
    unmergeable: bool = False
    user_notes_count: int = 0
    project_id: int | None = None


@dataclass(frozen=True)
class InboxEntry:
    inbox_id: str
    action: str  # mentioned | directly_addressed | review_requested | unmergeable | build_failed | ...
    ref: WorkRef
    author: str
    title: str
    body: str
    created_at: str
    url: str = ""


@dataclass(frozen=True)
class PeerStatus:
    state: PeerState
    reason: str = ""
    step: str = ""
    updated_at: str = ""

    def compact(self) -> str:
        bits = [self.state]
        if self.step:
            bits.append(self.step)
        if self.reason:
            bits.append(self.reason)
        return " · ".join(bits)


@dataclass(frozen=True)
class ForgeEvent:
    event_key: str
    target_id: str  # "" means unassigned inbox item
    ref: WorkRef
    kind: EventKind
    summary: str
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""


class ForgeSource(Protocol):
    forge: ForgeKind
    host: str

    async def probe_identity(self) -> str: ...
    async def fetch_inbox(self) -> list[InboxEntry]: ...
    async def fetch_item(self, ref: WorkRef) -> ItemSnapshot: ...
    async def fetch_notes_since(
        self, ref: WorkRef, after_note_id: int, *, after_review_note_id: int = 0
    ) -> list[NoteItem]: ...
    async def fetch_related_mrs(self, ref: WorkRef) -> list[ItemSnapshot]: ...
    async def aclose(self) -> None: ...


class PeerPresence(Protocol):
    """Optional read-only sidecar presence source (e.g. AI Org board)."""

    async def lookup(self, ref: WorkRef) -> PeerStatus | None: ...
    async def list_holds(self) -> list[tuple[WorkRef, PeerStatus]]: ...
    async def aclose(self) -> None: ...
