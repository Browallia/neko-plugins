"""Async read-only Forge sources (GitLab, GitHub) and optional PeerPresence via ctx.http.

Design invariants:
- Uses ONLY host-managed PluginHttpPort (ctx.http); zero bare httpx/urllib imports.
- ETag / If-None-Match conditional requests for O(1) polling.
- Separate cursors for GitHub issue comments vs PR inline review comments, with bounded pagination.
- PeerPresence requires HTTPS, disables redirects, uses Authorization Bearer header, and clears
  stale cache on 401/403.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

from neko_plugin_sdk import PluginHttpError, PluginHttpPort, redact

from .types import (
    InboxEntry,
    ItemSnapshot,
    NoteItem,
    PeerState,
    PeerStatus,
    WorkRef,
    parse_url,
    safe_text,
    valid_branch,
)

_MAX_NOTE_PAGES = 100
logger = logging.getLogger(__name__)


def _clean_host(base_url: str, *, require_https: bool = False) -> str:
    if require_https and not base_url.lower().startswith("https://"):
        raise ValueError("请填写完整的 https:// URL")
    if "?" in base_url or "#" in base_url or "\\" in base_url:
        raise ValueError("平台地址禁止包含内嵌凭证、查询参数或片段")
    return parse_url(base_url)[0]


def _project_path(repo: str) -> str:
    # GitLab requires a single encoded path segment, including subgroup separators.
    return "".join(
        chr(b)
        if b in b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~"
        else f"%{b:02X}"
        for b in repo.encode()
    )


def _friendly_http_error(platform: str, status_code: int) -> str:
    hints = {
        401: "令牌无效或已过期，请检查只读令牌",
        403: "权限不足或访问受限，请检查令牌权限",
        404: "目标仓库、Issue 或 PR/MR 不存在，或无访问权限",
        429: "请求过于频繁，请稍后重试",
    }
    detail = hints.get(status_code)
    return f"{platform} HTTP {status_code}（{detail}）" if detail else f"{platform} HTTP {status_code}"


class _ETagCache:
    """Bounded in-memory ETag -> JSON payload cache for conditional GETs."""

    def __init__(self, max_entries: int = 256):
        self._max = max_entries
        self._store: dict[str, tuple[str, Any]] = {}

    def etag_for(self, key: str) -> str | None:
        hit = self._store.get(key)
        return hit[0] if hit else None

    def payload_for(self, key: str) -> Any:
        hit = self._store.get(key)
        return hit[1] if hit else None

    def put(self, key: str, etag: str | None, payload: Any) -> None:
        if not etag:
            return
        if len(self._store) >= self._max and key not in self._store:
            oldest = next(iter(self._store))
            self._store.pop(oldest, None)
        self._store[key] = (etag, payload)


def _header(headers: Any, name: str) -> str | None:
    if not headers:
        return None
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v)
    return None


def _evidence_size(value):
    encoded = json.dumps(value, ensure_ascii=False)
    # The host escapes angle brackets in the untrusted prompt envelope.
    return len(encoded.encode()) + 5 * (encoded.count("<") + encoded.count(">"))


def _bounded_text(value, limit, token):
    # Redact before truncating so a recognizable secret cannot straddle the cut.
    text = str(value if value is not None else "")
    if token:
        text = redact(text, (token,))
    text = safe_text(text).encode("utf-8", "replace")[:limit].decode("utf-8", "ignore")
    # Fit serialization and envelope escaping in the same per-field byte budget.
    lo, hi = 0, len(text)
    while _evidence_size(text[:hi]) > limit:
        mid = (lo + hi) // 2
        if _evidence_size(text[:mid]) > limit:
            hi = mid
        else:
            lo = mid
        if hi - lo <= 1:
            return text[:lo]
    return text[:hi]


def _rows(rows, fields, budget, text):
    result = []
    for row in rows[:20]:
        if not isinstance(row, dict):
            continue
        item = {name: text(row.get(key), limit) for name, key, limit in fields}
        budget -= _evidence_size(item) + 2
        if budget < 0:
            break
        result.append(item)
    return result


async def _review_context(source, ref, files_path, file_fields, comment_paths):
    # One page per endpoint; no comment-driven requests, pagination or redirects.
    # Keep separately budgeted file names even when a patch is exceptionally large.
    async def first_page(path):
        try:
            data, _ = await source._get(path, params={"per_page": 20, "page": 1})
            return data if isinstance(data, list) else None
        except (PluginHttpError, ValueError):
            return None

    async with asyncio.timeout(10):
        snap = await source.fetch_item(ref, **({"checks": False} if ref.forge == "github" else {}))
        files, *comments = await asyncio.gather(first_page(files_path), *(first_page(p) for p in comment_paths.values()))

    def text(value, limit):
        return _bounded_text(value, limit, source._token)

    patch_key = "patch" if ref.forge == "github" else "diff"
    return {
        "metadata": {
            "ref": text(ref.key, 512), "url": text(ref.web_url, 720), "title": text(snap.title, 300),
            "author": text(snap.author, 128), "state": text(snap.state, 32),
            "head": text(snap.head_branch, 160), "base": text(snap.base_branch, 160),
            "head_sha": text(snap.head_sha, 64), "diff_stat": snap.diff_stat(),
            "body": text(snap.body, 1400),
        },
        "files": None if files is None else _rows(files, file_fields, 5000, text),
        "diff": None if files is None else _rows(files, (*file_fields, ("patch", patch_key, 4200)), 13000, text),
        "comments": {kind: None if rows is None else _rows(
            rows, (("body", "body", 900), ("path", "path", 160)), 1900, text,
        ) for kind, rows in zip(comment_paths, comments, strict=True)},
        "coverage": "First-page excerpts only; fields and lists can be truncated. Null means unavailable. "
                    "A missing patch does not imply an unchanged file.",
    }


class GitLabSource:
    forge = "gitlab"

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        http: PluginHttpPort,
        allow_private: bool = True,
    ):
        self.base_url = base_url.strip().rstrip("/")
        self.host = _clean_host(self.base_url, require_https=True)
        self._api_base = f"{self.base_url}/api/v4"
        self._token = token
        self._http = http
        self._allow_private = allow_private and self.host.split(":")[0].rstrip(".") != "gitlab.com"
        self._etag = _ETagCache()

    async def aclose(self) -> None:
        return None

    async def _get(self, path: str, *, params: dict[str, Any] | None = None) -> tuple[Any, Any]:
        url = f"{self._api_base}/{path.lstrip('/')}"
        cache_key = url + (
            "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items())) if params else ""
        )
        headers: dict[str, str] = {}
        if self._token:
            headers["PRIVATE-TOKEN"] = self._token
        if etag := self._etag.etag_for(cache_key):
            headers["If-None-Match"] = etag
        resp = await self._http.get(
            url,
            params=params,
            headers=headers,
            timeout=15.0,
            follow_redirects=False,
            allow_private=self._allow_private,
        )
        if resp.status_code == 304:
            cached = self._etag.payload_for(cache_key)
            if cached is not None:
                # A 304 need not repeat X-Next-Page. Keep it with the cached page.
                return cached
            headers.pop("If-None-Match", None)
            resp = await self._http.get(
                url,
                params=params,
                headers=headers,
                timeout=15.0,
                follow_redirects=False,
                allow_private=self._allow_private,
            )
        if resp.status_code >= 400:
            raise PluginHttpError(_friendly_http_error("GitLab", resp.status_code))
        data = resp.json()
        self._etag.put(cache_key, _header(resp.headers, "etag"), (data, resp.headers))
        return data, resp.headers

    async def probe_identity(self) -> str:
        data, _ = await self._get("user")
        return str((data or {}).get("username") or "").strip()

    async def fetch_inbox(self) -> list[InboxEntry]:
        rows, _ = await self._get("todos", params={"state": "pending", "per_page": 30})
        entries: list[InboxEntry] = []
        for row in rows or []:
            target = row.get("target") or {}
            project = row.get("project") or {}
            ttype = row.get("target_type")
            if ttype not in ("Issue", "MergeRequest"):
                continue
            repo = str(project.get("path_with_namespace") or "").strip("/")
            iid = target.get("iid")
            if not repo or not isinstance(iid, int):
                continue
            ref = WorkRef(
                "gitlab",
                self.host,
                repo,
                "mr" if ttype == "MergeRequest" else "issue",
                iid,
            )
            entries.append(
                InboxEntry(
                    inbox_id=str(row.get("id")),
                    action=str(row.get("action_name") or ""),
                    ref=ref,
                    author=str((row.get("author") or {}).get("username") or ""),
                    title=str(target.get("title") or ""),
                    source_branch=str(target.get("source_branch") or ""),
                    body=str(row.get("body") or ""),
                    created_at=str(row.get("created_at") or ""),
                    url=str(row.get("target_url") or ref.web_url),
                )
            )
        return entries

    async def fetch_item(self, ref: WorkRef) -> ItemSnapshot:
        encoded = _project_path(ref.repo)
        seg = "merge_requests" if ref.kind == "mr" else "issues"
        data, _ = await self._get(f"projects/{encoded}/{seg}/{ref.iid}")
        pipe = data.get("head_pipeline") or data.get("pipeline") or {}
        merge_status = str(data.get("merge_status") or "")
        detailed = str(data.get("detailed_merge_status") or "")
        unmergeable = bool(
            data.get("has_conflicts")
            or merge_status == "cannot_be_merged"
            or detailed in ("conflict", "need_rebase", "broken_status")
        )
        return ItemSnapshot(
            ref=ref,
            title=str(data.get("title") or ""),
            state=str(data.get("state") or "opened"),
            updated_at=str(data.get("updated_at") or ""),
            created_at=str(data.get("created_at") or ""),
            author=str((data.get("author") or {}).get("username") or ""),
            assignees=tuple(
                str(a.get("username") or "").strip().lower()
                for a in (data.get("assignees") or [])
                if isinstance(a, dict) and a.get("username")
            ),
            web_url=str(data.get("web_url") or ref.web_url),
            head_sha=str(data.get("sha") or ""),
            merge_commit_sha=str(data.get("merge_commit_sha") or ""),
            draft=bool(data.get("draft") or data.get("work_in_progress")),
            pipeline_status=str(pipe.get("status") or ""),
            pipeline_id=str(pipe.get("id") or ""),
            unmergeable=unmergeable,
            user_notes_count=int(data.get("user_notes_count") or 0),
            project_id=data.get("project_id") if isinstance(data.get("project_id"), int) else None,
            head_branch=str(data.get("source_branch") or ""),
            base_branch=str(data.get("target_branch") or ""),
            # GitLab can return e.g. "1000+"; do not report it as an exact count.
            additions=data.get("additions"),
            deletions=data.get("deletions"),
            changed_files=int(count) if (count := str(data.get("changes_count", ""))).isascii()
            and count.isdigit() and len(count) <= 9 else None,
            body=str(data.get("description") or ""),
        )

    async def fetch_review_context(self, ref: WorkRef) -> dict:
        path = f"projects/{_project_path(ref.repo)}/merge_requests/{ref.iid}"
        return await _review_context(self, ref, f"{path}/diffs", (
            ("path", "new_path", 240), ("previous_path", "old_path", 240),
        ), {"notes": f"{path}/notes"})

    async def fetch_notes_since(
        self, ref: WorkRef, after_note_id: int, *, after_review_note_id: int = 0
    ) -> list[NoteItem]:
        """Paginate /discussions so ordinary comments and inline diff threads are all captured."""
        encoded = _project_path(ref.repo)
        seg = "merge_requests" if ref.kind == "mr" else "issues"
        items: list[NoteItem] = []
        page = 1
        for _ in range(_MAX_NOTE_PAGES):
            discussions, headers = await self._get(
                f"projects/{encoded}/{seg}/{ref.iid}/discussions",
                params={"per_page": 50, "page": page},
            )
            if not discussions:
                break
            for disc in discussions:
                for note in disc.get("notes") or []:
                    nid = note.get("id")
                    if not isinstance(nid, int) or nid <= after_note_id:
                        continue
                    if note.get("system"):
                        continue
                    pos = note.get("position") or {}
                    path = pos.get("new_path") or pos.get("old_path") or ""
                    line = pos.get("new_line") or pos.get("old_line")
                    loc = f"{path}:{line}" if path and line else str(path)
                    items.append(
                        NoteItem(
                            note_id=nid,
                            author=str((note.get("author") or {}).get("username") or ""),
                            body=str(note.get("body") or ""),
                            created_at=str(note.get("created_at") or ""),
                            location=loc,
                            system=False,
                            url=f"{ref.web_url}#note_{nid}",
                        )
                    )
            next_page = (_header(headers, "x-next-page") or "").strip()
            if next_page:
                if not next_page.isdigit() or int(next_page) <= page:
                    raise PluginHttpError("GitLab 返回了无效的讨论分页，稍后重试")
                page = int(next_page)
            elif len(discussions) == 50:
                page += 1
            else:
                break
        else:
            # New replies may be attached to old discussions. Never advance a
            # cursor on partial data, even when the upstream pagination loops.
            raise PluginHttpError("GitLab 讨论分页超过检查上限，未更新进度")
        items.sort(key=lambda n: n.note_id)
        return items

    async def fetch_related_mrs(self, ref: WorkRef) -> list[ItemSnapshot]:
        if ref.kind != "issue":
            return []
        encoded = _project_path(ref.repo)
        rows, _ = await self._get(f"projects/{encoded}/issues/{ref.iid}/related_merge_requests")
        results: list[ItemSnapshot] = []
        for mr in rows or []:
            iid = mr.get("iid")
            if not isinstance(iid, int):
                continue
            web = str(mr.get("web_url") or "")
            try:
                mr_ref = (
                    WorkRef.parse(web) if web else WorkRef("gitlab", self.host, ref.repo, "mr", iid)
                )
            except ValueError:
                mr_ref = WorkRef("gitlab", self.host, ref.repo, "mr", iid)
            results.append(
                ItemSnapshot(
                    ref=mr_ref,
                    title=str(mr.get("title") or ""),
                    state=str(mr.get("state") or "opened"),
                    updated_at=str(mr.get("updated_at") or ""),
                    created_at=str(mr.get("created_at") or ""),
                    author=str((mr.get("author") or {}).get("username") or ""),
                    web_url=web or mr_ref.web_url,
                    head_sha=str(mr.get("sha") or ""),
                    merge_commit_sha=str(mr.get("merge_commit_sha") or ""),
                    draft=bool(mr.get("draft") or mr.get("work_in_progress")),
                    project_id=mr.get("project_id") if isinstance(mr.get("project_id"), int) else None,
                )
            )
        return results

    async def fetch_reviews_since(self, ref: WorkRef, after_review_id: int) -> list[NoteItem]:
        # GitLab reviews are already part of discussions.
        return []

    async def find_open_mr(self, repo: str, branch: str) -> WorkRef | None:
        if not valid_branch(branch):
            return None
        rows, _ = await self._get(
            f"projects/{_project_path(repo)}/merge_requests",
            params={"state": "opened", "source_branch": branch},
        )
        for row in rows or []:
            if (
                row.get("state", "opened") == "opened"
                and row.get("source_branch", branch) == branch
                and row.get("source_project_id") == row.get("target_project_id")
                and isinstance(row.get("iid"), int)
            ):
                return WorkRef("gitlab", self.host, repo, "mr", row["iid"])
        return None


class GitHubSource:
    forge = "github"

    def __init__(
        self,
        base_url: str = "https://api.github.com",
        token: str = "",
        *,
        http: PluginHttpPort,
        web_host: str = "",
        allow_private: bool = False,
    ):
        self.base_url = base_url.strip().rstrip("/")
        api_host = _clean_host(self.base_url, require_https=True)
        self.host = web_host.lower() or api_host.removeprefix("api.")
        self._token = token
        self._http = http
        self._allow_private = allow_private and api_host.split(":")[0].rstrip(".") not in {"api.github.com", "github.com"}
        self._etag = _ETagCache()

    async def aclose(self) -> None:
        return None

    async def _get(self, path: str, *, params: dict[str, Any] | None = None) -> tuple[Any, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        cache_key = url + (
            "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items())) if params else ""
        )
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "Neko-Git-Collab"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if etag := self._etag.etag_for(cache_key):
            headers["If-None-Match"] = etag
        resp = await self._http.get(
            url,
            params=params,
            headers=headers,
            timeout=15.0,
            follow_redirects=False,
            allow_private=self._allow_private,
        )
        if resp.status_code == 304:
            cached = self._etag.payload_for(cache_key)
            if cached is not None:
                return cached
            headers.pop("If-None-Match", None)
            resp = await self._http.get(
                url,
                params=params,
                headers=headers,
                timeout=15.0,
                follow_redirects=False,
                allow_private=self._allow_private,
            )
        if resp.status_code >= 400:
            raise PluginHttpError(_friendly_http_error("GitHub", resp.status_code))
        data = resp.json()
        self._etag.put(cache_key, _header(resp.headers, "etag"), (data, resp.headers))
        return data, resp.headers

    async def probe_identity(self) -> str:
        data, _ = await self._get("user")
        return str((data or {}).get("login") or "").strip()

    async def fetch_inbox(self) -> list[InboxEntry]:
        rows, _ = await self._get("notifications", params={"all": "false", "per_page": 30})
        entries: list[InboxEntry] = []
        for row in rows or []:
            subject = row.get("subject") or {}
            stype = subject.get("type")
            if stype not in ("Issue", "PullRequest"):
                continue
            repo = str((row.get("repository") or {}).get("full_name") or "").strip("/")
            subj_url = str(subject.get("url") or "")
            tail = subj_url.rstrip("/").rsplit("/", 1)[-1]
            if not repo or not tail.isdigit():
                continue
            ref = WorkRef(
                "github",
                self.host,
                repo,
                "mr" if stype == "PullRequest" else "issue",
                int(tail),
            )
            entries.append(
                InboxEntry(
                    # GitHub reuses the thread id across multiple notifications.
                    inbox_id=f"{row.get('id')}@{row.get('updated_at') or ''}",
                    action=str(row.get("reason") or ""),
                    ref=ref,
                    author="",
                    title=str(subject.get("title") or ""),
                    body="",
                    created_at=str(row.get("updated_at") or ""),
                    url=ref.web_url,
                )
            )
        return entries

    async def fetch_item(self, ref: WorkRef, *, checks=True) -> ItemSnapshot:
        seg = "pulls" if ref.kind == "mr" else "issues"
        data, _ = await self._get(f"repos/{ref.repo}/{seg}/{ref.iid}")
        state = "merged" if data.get("merged_at") else str(data.get("state") or "open")
        if state == "open":
            state = "opened"
        head = data.get("head") or {}
        mergeable_state = str(data.get("mergeable_state") or "")
        unmergeable = data.get("mergeable") is False or mergeable_state == "dirty"
        sha = str(head.get("sha") or "")
        pipeline_status = pipeline_id = ""
        if checks and ref.kind == "mr" and state == "opened" and sha:
            try:
                pipeline_status, pipeline_id = await self._check_status(ref.repo, sha)
            except PluginHttpError as exc:
                # Checks read permission is independent of PR read permission.
                logger.warning("GitHub checks: %s", safe_text(str(exc)))
                pipeline_status = "unavailable"
        return ItemSnapshot(
            ref=ref,
            title=str(data.get("title") or ""),
            state=state,
            updated_at=str(data.get("updated_at") or ""),
            created_at=str(data.get("created_at") or ""),
            author=str((data.get("user") or {}).get("login") or ""),
            assignees=tuple(
                str(a.get("login") or "").strip().lower()
                for a in (data.get("assignees") or [])
                if isinstance(a, dict) and a.get("login")
            ),
            web_url=str(data.get("html_url") or ref.web_url),
            head_sha=sha,
            head_branch=str(head.get("ref") or ""),
            base_branch=str((data.get("base") or {}).get("ref") or ""),
            additions=data.get("additions"),
            deletions=data.get("deletions"),
            changed_files=data.get("changed_files"),
            body=str(data.get("body") or ""),
            pipeline_status=pipeline_status,
            pipeline_id=pipeline_id,
            merge_commit_sha=str(data.get("merge_commit_sha") or ""),
            draft=bool(data.get("draft")),
            unmergeable=unmergeable,
            user_notes_count=int(data.get("comments") or 0) + int(data.get("review_comments") or 0),
        )

    async def fetch_review_context(self, ref: WorkRef) -> dict:
        path = f"repos/{ref.repo}/pulls/{ref.iid}"
        return await _review_context(self, ref, f"{path}/files", (
            ("path", "filename", 240), ("previous_path", "previous_filename", 240), ("status", "status", 32),
        ), {"discussion": f"repos/{ref.repo}/issues/{ref.iid}/comments",
            "inline": f"{path}/comments", "reviews": f"{path}/reviews"})

    async def _check_status(self, repo: str, sha: str) -> tuple[str, str]:
        running = passed = False
        seen = 0
        for page in range(1, _MAX_NOTE_PAGES + 1):
            data, _ = await self._get(
                f"repos/{repo}/commits/{sha}/check-runs",
                params={"per_page": 100, "page": page},
            )
            runs = data.get("check_runs") or []
            for run in runs:
                if run.get("conclusion") in {
                    "failure",
                    "timed_out",
                    "action_required",
                    "startup_failure",
                    "stale",
                    "cancelled",
                }:
                    return "failed", str(run.get("id") or "")
                passed |= run.get("conclusion") == "success"
                if run.get("status") != "completed" and not run.get("conclusion"):
                    running = True
            seen += len(runs)
            if not runs or seen >= data.get("total_count", seen):
                break
        else:
            return "running", ""
        # GitHub Actions uses check runs. External CI may only set commit statuses.
        combined, _ = await self._get(f"repos/{repo}/commits/{sha}/status")
        if combined.get("total_count"):
            state = combined.get("state")
            if state in {"failure", "error"}:
                failed = next((x for x in combined.get("statuses", []) if x.get("state") in {"failure", "error"}), {})
                return "failed", str(failed.get("id") or "")
            running |= state == "pending"
            passed |= state == "success"
        return ("running" if running else ("success" if passed else "skipped" if seen else "")), ""

    async def find_open_mr(self, repo: str, branch: str) -> WorkRef | None:
        if not valid_branch(branch):
            return None
        owner = repo.split("/", 1)[0]
        rows, _ = await self._get(
            f"repos/{repo}/pulls", params={"state": "open", "head": f"{owner}:{branch}"}
        )
        for row in rows or []:
            head = row.get("head") or {}
            if (
                row.get("state", "open") == "open"
                and head.get("ref", branch) == branch
                and (head.get("repo") or {}).get("full_name", repo).lower() == repo.lower()
                and isinstance(row.get("number"), int)
            ):
                return WorkRef("github", self.host, repo, "mr", row["number"])
        return None

    async def _paginate_comments(self, path: str, cursor: int) -> list[dict[str, Any]]:
        # GitHub lists these endpoints oldest first. Only take page numbers
        # from Link, never follow an arbitrary URL with the user's credentials.
        async def fetch(page):
            return await self._get(path, params={"per_page": 50, "page": page})

        first, headers = await fetch(1)
        link = _header(headers, "link") or ""
        last = re.search(r'<[^>]*[?&]page=(\d+)[^>]*>;\s*rel="last"', link)
        collected = list(first)
        if last and int(last[1]) > 1:
            end = int(last[1])
            for page in range(end, 1, -1):
                if end - page >= _MAX_NOTE_PAGES - 1:
                    raise PluginHttpError("GitHub 评论分页超过检查上限，未更新进度")
                rows, _ = await fetch(page)
                collected.extend(rows)
                if cursor and rows and all(isinstance(r.get("id"), int) and r["id"] <= cursor for r in rows):
                    break
            collected.sort(key=lambda row: row.get("id") or 0)
            return collected
        rows = first
        for page in range(2, _MAX_NOTE_PAGES + 1):
            if len(rows) < 50:
                return collected
            rows, _ = await fetch(page)
            collected.extend(rows)
        if len(rows) == 50:
            raise PluginHttpError("GitHub 评论分页超过检查上限，未更新进度")
        return collected

    async def fetch_notes_since(
        self, ref: WorkRef, after_note_id: int, *, after_review_note_id: int = 0
    ) -> list[NoteItem]:
        """Use independent cursors for issue comments vs PR inline review comments."""
        items: list[NoteItem] = []
        issue_comments = await self._paginate_comments(f"repos/{ref.repo}/issues/{ref.iid}/comments", after_note_id)
        for row in issue_comments:
            nid = row.get("id")
            if isinstance(nid, int) and nid > after_note_id:
                items.append(
                    NoteItem(
                        note_id=nid,
                        author=str((row.get("user") or {}).get("login") or ""),
                        body=str(row.get("body") or ""),
                        created_at=str(row.get("created_at") or ""),
                        url=str(row.get("html_url") or ""),
                    )
                )
        if ref.kind == "mr":
            review_comments = await self._paginate_comments(
                f"repos/{ref.repo}/pulls/{ref.iid}/comments", after_review_note_id
            )
            for row in review_comments:
                nid = row.get("id")
                if isinstance(nid, int) and nid > after_review_note_id:
                    path = str(row.get("path") or "")
                    line = row.get("line") or row.get("original_line")
                    loc = f"{path}:{line}" if path and line else path
                    items.append(
                        NoteItem(
                            note_id=nid,
                            author=str((row.get("user") or {}).get("login") or ""),
                            body=str(row.get("body") or ""),
                            created_at=str(row.get("created_at") or ""),
                            location=loc or "inline",
                            url=str(row.get("html_url") or ""),
                        )
                    )
        items.sort(key=lambda n: (n.created_at, n.note_id))
        return items

    async def fetch_related_mrs(self, ref: WorkRef) -> list[ItemSnapshot]:
        return []

    async def fetch_reviews_since(self, ref: WorkRef, after_review_id: int) -> list[NoteItem]:
        if ref.kind != "mr":
            return []
        rows = await self._paginate_comments(f"repos/{ref.repo}/pulls/{ref.iid}/reviews", after_review_id)
        reviews = []
        for row in rows:
            rid = row.get("id")
            state = str(row.get("state") or "").upper()
            body = str(row.get("body") or "").strip()
            if not isinstance(rid, int) or rid <= after_review_id:
                continue
            if state not in ("CHANGES_REQUESTED", "APPROVED") and not (state == "COMMENTED" and body):
                continue
            reviews.append(
                NoteItem(
                    rid,
                    str((row.get("user") or {}).get("login") or ""),
                    body,
                    str(row.get("submitted_at") or ""),
                    url=str(row.get("html_url") or ""),
                    review_state=state,
                )
            )
        return reviews


class AiOrgPresence:
    """Optional, read-only, TTL-cached HTTPS PeerPresence adapter via managed ctx.http.

    Uses Authorization Bearer header (never ?k= query secrets), disables redirects,
    and clears stale cache on 401/403.
    """

    def __init__(
        self,
        base_url: str,
        access_key: str = "",
        *,
        http: PluginHttpPort,
        ttl_sec: float = 60.0,
        allow_private: bool = True,
    ):
        self.base_url = base_url.strip().rstrip("/")
        _clean_host(self.base_url, require_https=True)
        self._access_key = access_key.strip()
        self._http = http
        self._ttl_sec = ttl_sec
        self._allow_private = allow_private
        self._cached_at = 0.0
        self._by_ref: dict[str, PeerStatus] = {}
        self._holds: list[tuple[WorkRef, PeerStatus]] = []

    async def aclose(self) -> None:
        return None

    def _clear_cache(self) -> None:
        self._by_ref = {}
        self._holds = []
        self._cached_at = 0.0

    async def _refresh_if_needed(self) -> None:
        now = time.monotonic()
        if self._cached_at and (now - self._cached_at) < self._ttl_sec:
            return
        headers: dict[str, str] = {}
        if self._access_key:
            headers["Authorization"] = f"Bearer {self._access_key}"
        try:
            resp = await self._http.get(
                f"{self.base_url}/state.json",
                headers=headers,
                timeout=6.0,
                follow_redirects=False,
                allow_private=self._allow_private,
            )
            if resp.status_code in (401, 403):
                self._clear_cache()
                return
            if resp.status_code >= 400:
                return
            data = resp.json()
        except (PluginHttpError, ValueError, OSError):
            return
        if not isinstance(data, dict):
            return
        by_ref: dict[str, PeerStatus] = {}
        holds: list[tuple[WorkRef, PeerStatus]] = []
        for bucket, default_state in (
            ("items", "running"),
            ("waiting", "idle"),
            ("done", "done"),
        ):
            for item in data.get(bucket) or []:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "")
                if not url:
                    continue
                try:
                    ref = WorkRef.parse(url)
                except ValueError:
                    continue
                raw_state = str(item.get("status") or item.get("state") or default_state).lower()
                state: PeerState = (
                    raw_state
                    if raw_state in ("running", "queued", "hold", "idle", "done")
                    else "unknown"
                )
                trail = item.get("trail") or []
                step = str(trail[-1][0]) if trail and isinstance(trail[-1], list) and trail[-1] else ""
                reason = str(item.get("asked") or item.get("skip") or "").strip()
                status = PeerStatus(
                    state=state,
                    reason=reason,
                    step=step,
                    updated_at=str(item.get("at") or ""),
                )
                if ref.key not in by_ref:
                    by_ref[ref.key] = status
                if state == "hold":
                    holds.append((ref, status))
        self._by_ref = by_ref
        self._holds = holds
        self._cached_at = now

    async def lookup(self, ref: WorkRef) -> PeerStatus | None:
        await self._refresh_if_needed()
        return self._by_ref.get(ref.key)

    async def list_holds(self) -> list[tuple[WorkRef, PeerStatus]]:
        await self._refresh_if_needed()
        return list(self._holds)
