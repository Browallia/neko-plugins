"""Pure data primitives and protocols for generic GitLab/GitHub collaboration."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, get_args

from pydantic import AnyHttpUrl

from neko_plugin_sdk import redact, redact_secrets

ForgeKind = Literal["gitlab", "github"]
SourceKey = tuple[ForgeKind, str]
Intent = Literal["own_pr", "delegate", "dependency", "mention_only"]
INTENTS = get_args(Intent)
WorkKind = Literal["issue", "mr"]
EventKind = Literal[
    "comment_added",
    "mr_discovered",
    "mr_updated",
    "mr_attention",
    "mr_merged",
    "item_closed",
    "peer_hold",
    "inbox_item",
]
PeerState = Literal["running", "queued", "hold", "idle", "done", "unknown"]

_GITLAB_PATH_RE = re.compile(r"^/(.+?)/-/(issues|merge_requests)/(\d+)$")
_GITHUB_PATH_RE = re.compile(r"^/([^/]+/[^/]+)/(issues|pull)/(\d+)$")
_REF_RE = re.compile(r"^(gitlab|github):([^/@\s]+):([^:]+):(issue|mr):(\d+)$")
_COMMIT_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")


def is_commit_sha(value: object) -> bool:
    return isinstance(value, str) and _COMMIT_SHA_RE.fullmatch(value) is not None


def safe_text(text: str) -> str:
    # A preceding token= can otherwise consume the PEM header before block redaction.
    if "-----BEGIN " in text:
        text = redact_secrets(text)
    text = re.sub(
        r"""(?i)\b(?:(?:access[_-]?)?token|password|api[_-]?key)["']?\s*[:=]\s*"""
        r"""(?:bearer\s+)?(?:"[^"\n]*"|'[^'\n]*'|\S+)"""
        r"|(?a:\b(?:sk-|gh[pousr]_|github_pat_|glpat-)[\w-]{16,})",
        "[已脱敏]", text,
    )
    return redact_secrets(redact(text))


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def parse_url(raw: str) -> tuple[str, str]:
    if not re.match(r"^https?://", raw, re.IGNORECASE):
        raise ValueError("无效的 HTTP(S) 地址")
    try:
        url = AnyHttpUrl(raw)
    except ValueError:
        raise ValueError("无效的 HTTP(S) 地址") from None
    if url.username or url.password or not url.host:
        raise ValueError("地址禁止包含内嵌凭证")
    host = url.host.lower()
    if url.port and url.port != (443 if url.scheme == "https" else 80):
        host += f":{url.port}"
    return host, (url.path or "").rstrip("/")


def valid_branch(branch: str) -> bool:
    name = branch.casefold()
    return bool(
        name
        and name not in {"main", "master", "develop", "head", "release"}
        and not name.startswith(("release/", "refs/", "origin/", "-", "/"))
        and not name.endswith(("/", ".", ".lock"))
        and not re.search(r"[\s~^:?*\[\\]|\.\.|//|@\{", name)
    )


def owner_key(target_id: str) -> str:
    return target_id if not target_id or ":" in target_id else f"project:{target_id}"


def validate_repo(host: str, repo: str) -> None:
    if (
        not re.fullmatch(r"[\w.-]+(?::\d+)?|\[[\da-f:]+\](?::\d+)?", host)
        or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", repo)
        or any(part in (".", "..") for part in repo.split("/"))
        or safe_text(host) != host
        or safe_text(repo) != repo
    ):
        raise ValueError("无效的仓库地址")


@dataclass(frozen=True)
class WorkRef:
    forge: ForgeKind
    host: str
    repo: str
    kind: WorkKind
    iid: int

    def __post_init__(self):
        validate_repo(self.host, self.repo)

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
        host, path = parse_url(text)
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
        raise ValueError("不支持的 Issue/PR/MR 链接格式")


@dataclass(frozen=True)
class NoteItem:
    note_id: int
    author: str
    body: str
    created_at: str
    location: str = ""  # Optional diff file:line for inline code review comments.
    system: bool = False
    url: str = ""
    review_state: str = ""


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
    pipeline_id: str = ""
    head_branch: str = ""
    base_branch: str = ""
    additions: int | None = None
    deletions: int | None = None
    changed_files: int | None = None
    body: str = ""
    head_repo: str = ""
    merged_at: str = ""
    base_sha: str = ""  # Target-side commit, not the head or a merge base.
    default_branch: str = ""
    private: bool | None = None  # Unknown must not be treated as public.

    def diff_stat(self) -> dict[str, int]:
        return {name: value for name in ("additions", "deletions", "changed_files")
                if type(value := getattr(self, name)) is int and 0 <= value <= 10**9}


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
    source_branch: str = ""
    object_only: bool = False  # The notification points to the item, not a comment.


@dataclass(frozen=True)
class PeerStatus:
    state: PeerState
    reason: str = ""
    step: str = ""
    updated_at: str = ""

    def compact(self) -> str:
        state_labels = {
            "running": "处理中",
            "queued": "排队中",
            "hold": "等待确认",
            "idle": "空闲",
            "done": "已完成",
            "unknown": "状态未知",
        }
        bits = [state_labels.get(self.state, "状态未知")]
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
    async def fetch_review_context(self, ref: WorkRef, context=None) -> dict: ...
    async def fetch_notes_since(
        self, ref: WorkRef, after_note_id: int, *, after_review_note_id: int = 0
    ) -> list[NoteItem]: ...
    async def fetch_related_mrs(self, ref: WorkRef) -> list[ItemSnapshot]: ...
    async def fetch_reviews_since(self, ref: WorkRef, after_review_id: int) -> list[NoteItem]: ...
    # Optional at runtime. Return an empty string when the author is unknown.
    async def fetch_commit_author(self, ref: WorkRef, sha: str) -> str: ...
    async def find_open_mr(self, repo: str, branch: str) -> WorkRef | None: ...
    async def aclose(self) -> None: ...


class PeerPresence(Protocol):
    """Optional read-only sidecar presence source (e.g. AI Org board)."""

    async def lookup(self, ref: WorkRef) -> PeerStatus | None: ...
    async def list_holds(self) -> list[tuple[WorkRef, PeerStatus]]: ...
    async def aclose(self) -> None: ...
