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
import fnmatch
import json
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any

from neko_plugin_sdk import PluginHttpError, PluginHttpPort, redact

from .types import (
    InboxEntry,
    ItemSnapshot,
    NoteItem,
    PeerState,
    PeerStatus,
    WorkRef,
    parse_timestamp,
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


def _evidence_text(value, token):
    # Redact before truncating so a recognizable secret cannot straddle the cut.
    text = str(value if value is not None else "")
    if token:
        text = redact(text, (token,))
    return safe_text(text).encode("utf-8", "replace").decode()


def _github_login(value, token):
    if (isinstance(value, str) and _evidence_text(value, token) == value
            and re.fullmatch(r"[A-Za-z0-9_-]{1,100}(?:\[bot\])?", value)):
        return value
    return ""


def _fit_text(text, limit):
    text = text.encode()[:limit].decode("utf-8", "ignore")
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


def _bounded_text(value, limit, token):
    return _fit_text(_evidence_text(value, token), limit)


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


def _comment_rows(rows, ref, budget, token, *, body_limit, all_pages):
    if rows is None:
        return None, {"fetched": None, "included": 0, "truncated_bodies": 0, "complete": False}
    rows = [row for row in rows if not (
        ref.forge == "gitlab" and isinstance(row, dict) and row.get("system")
    )]
    result, truncated = [], 0
    for row in rows[:20]:
        if not isinstance(row, dict):
            continue
        user = row.get("user") or row.get("author")
        user = user if isinstance(user, dict) else {}
        note_id = row.get("id")
        url = row.get("html_url")
        if not url and ref.forge == "gitlab" and type(note_id) is int:
            url = f"{ref.web_url}#note_{note_id}"
        position = row.get("position")
        position = position if isinstance(position, dict) else {}
        item = {}
        if type(note_id) is int:
            item["id"] = note_id
        for key, value, limit in (
            ("author", user.get("login") or user.get("username"), 128),
            ("created_at", row.get("submitted_at") or row.get("created_at"), 64),
            ("url", url, 720),
            ("state", row.get("state"), 48),
            ("path", row.get("path") or position.get("new_path") or position.get("old_path"), 160),
        ):
            if value:
                item[key] = _bounded_text(value, limit, token)
        line = row.get("line") or row.get("original_line") or position.get("new_line") or position.get("old_line")
        if type(line) is int:
            item["line"] = line
        item["body"] = ""
        available = budget - _evidence_size(item)
        if available < 2:
            break
        body = _evidence_text(row.get("body"), token)
        item["body"] = _fit_text(body, min(body_limit, available))
        truncated += item["body"] != body
        budget -= _evidence_size(item) + 2  # List separators and brackets.
        result.append(item)
    return result, {
        "fetched": len(rows), "included": len(result), "truncated_bodies": truncated,
        "complete": all_pages and len(result) == len(rows) and not truncated,
    }


_SHA = re.compile(r"[0-9a-fA-F]{40}")
_BUILD_FILES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "*.lock", "*.min.js", "*.min.css",
                "*.map", "*.zip", "*.gz", "*.tar", "*.tgz", "*.jar", "*.7z", "*.wasm", "*.pdf", "*.png", "*.jpg")
_BOUNDARY_WORDS = frozenset("""
    acl api approval approvals auth authentication authorization authn authz credential credentials
    iam manifest manifests migration migrations oauth oauth2 permission permissions persistence
    policy policies protocol protocols rbac safety schema schemas sdk secret secrets security
    storage version versions
""".split())
_BUILD_CONFIG = frozenset("""
    cmakelists.txt dockerfile go.mod makefile meson.build package.json plugin.json
    pom.xml pyproject.toml setup.cfg setup.py cargo.toml gemfile build.gradle
    build.gradle.kts settings.gradle settings.gradle.kts
""".split())


def _object(value):
    return value if isinstance(value, dict) else {}


def _base_sha(value, token):
    # Never make a truncated hash, branch or user-supplied context into a pin.
    if isinstance(value, str) and _SHA.fullmatch(value) and _evidence_text(value, token) == value:
        return value
    return ""


def _skip_patch(path):
    parts = path.lower().split("/")
    return (any(part in {"dist", "build", "node_modules", "target", "__pycache__"} for part in parts[:-1])
            or any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in _BUILD_FILES))


def _diff_tier(path: str) -> int:
    parts = path.lower().split("/")
    name = parts[-1]
    if _skip_patch(path) or name.endswith((".md", ".rst")):
        return 3
    if (any(part in {"test", "tests", "__tests__", "spec", "specs"} for part in parts[:-1])
            or re.search(r"^(?:test_|conftest\.)|[._-](?:test|spec)\.", name)):
        return 2
    # Split identifiers rather than matching substrings ('author' is not 'auth').
    words = re.split(r"[^a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", path).lower())
    if (name in _BUILD_CONFIG or name.startswith(("dockerfile.", "requirements", "tsconfig.",
                                                  "vite.config.", "webpack.config.", "rollup.config."))
            or _BOUNDARY_WORDS.intersection(words)):
        return 0
    return 1


def _review_patches(candidates, key, previous_key, patch_key, token, *, expanded):
    tiers = {str(tier): dict(eligible=0, included=0, partial=0, omitted=0) for tier in range(4)}
    eligible = []
    index_only = 0
    for row in candidates or []:
        path = row.get(key) or row.get(previous_key) or ""
        previous = row.get(previous_key)
        if not isinstance(path, str) or not path:
            continue
        if _skip_patch(path):
            index_only += 1
        elif isinstance(row.get(patch_key), str) and row[patch_key]:
            tier = _diff_tier(path)
            if isinstance(previous, str) and previous and previous != path:
                tier = min(tier, _diff_tier(previous))
            eligible.append((tier, path, row[patch_key]))
            tiers[str(tier)]["eligible"] += 1

    patches = []
    budget = 180 * 1024 if expanded else 12000
    # Stable within a tier; consider all fetched pages before spending patch budget.
    for tier, raw_path, raw_patch in sorted(eligible, key=lambda entry: entry[0]):
        counts = tiers[str(tier)]
        path = _bounded_text(raw_path, 360, token)
        remaining = budget - _evidence_size({"path": path, "patch": ""}) - 2
        if remaining < 64:
            break
        full_patch = _evidence_text(raw_patch, token)
        patch = _fit_text(full_patch, min(remaining, 32000 if expanded else 4200))
        item = {"path": path, "patch": patch}
        budget -= _evidence_size(item) + 2
        patches.append(item)
        counts["included"] += 1
        counts["partial"] += patch != full_patch
    for counts in tiers.values():
        counts["omitted"] = counts["eligible"] - counts["included"]
    return patches, tiers, index_only


def _last_page(headers):
    # Reconstruct requests on the original endpoint; never follow a Link URL with credentials.
    match = re.search(r'<[^>]*[?&]page=(\d{1,9})[^>]*>;\s*rel="last"', _header(headers, "link") or "")
    return int(match[1]) if match else 1


def _has_next_page(headers):
    return bool((_header(headers, "x-next-page") or "").strip()
                or 'rel="next"' in (_header(headers, "link") or ""))


async def _optional(source, path, params=None):
    try:
        async with asyncio.timeout(4):
            return await source._get(path, params=params)
    except (PluginHttpError, ValueError, OSError, TimeoutError):
        return None, {}


async def _review_context(source, ref, files_path, file_fields, comment_paths, context=None):
    github = ref.forge == "github"
    # Older hosts drop an entire response above 32 KiB; keep their excerpts compact.
    expanded = context is not None
    async with asyncio.timeout(5):
        snap = await source.fetch_item(ref, **({"checks": False} if github else {"project_metadata": True}))
    sha = snap.head_sha
    commit_root = f"repos/{ref.repo}/commits/{sha}"

    async def file_pages():
        files = []
        count = 100 if expanded else 20
        for page in range(1, (3 if expanded else 1) + 1):
            rows, _ = await _optional(source, files_path, {"per_page": count, "page": page})
            if not isinstance(rows, list):
                return files or None
            files.extend(rows[:count])
            if len(rows) < count or snap.changed_files == len(files):
                break
        return files

    async def latest(path):
        params = {"per_page": 20, "page": 1}
        rows, headers = await _optional(source, path, params)
        if not isinstance(rows, list):
            return None, False
        if not github:  # GitLab notes default to newest first.
            return rows, not _has_next_page(headers) and _last_page(headers) == 1
        last = _last_page(headers)
        if last > 1:
            tail, tail_headers = await _optional(source, path, dict(params, page=last))
            if not isinstance(tail, list):
                return None, False
            if last > 2:
                rows = []
                if len(tail) < 20:
                    rows, _ = await _optional(source, path, dict(params, page=last - 1))
            rows = (rows if isinstance(rows, list) else []) + tail
            return list(reversed(rows)), last == 2 and not _has_next_page(tail_headers)
        return list(reversed(rows)), not _has_next_page(headers)

    async def delta():
        prev = (context or {}).get("prev_sha")
        if (context or {}).get("head_sha") not in (None, "", sha):
            return None, "pr (head changed since notification)"
        if not (github and prev and _SHA.fullmatch(sha)
                and isinstance(prev, str) and _SHA.fullmatch(prev) and prev != sha):
            return None, "pr"
        rows = await source.compare_files(ref, prev, sha)
        if rows is not None:
            return rows, "compare"
        commit, _ = await _optional(source, commit_root)
        if isinstance(commit, dict) and commit.get("sha") == sha and isinstance(commit.get("files"), list):
            return commit["files"], "head commit only"
        return None, "pr (comparison unavailable)"

    async def checks():
        if not github or not _SHA.fullmatch(sha):
            return None
        (data, _), (status, _) = await asyncio.gather(
            _optional(source, commit_root + "/check-runs", {"per_page": 100}),
            _optional(source, commit_root + "/status", {"per_page": 1}),
        )
        ci = {"head_sha": sha}
        if isinstance(data, dict) and isinstance(data.get("check_runs"), list):
            ci["runs"] = _rows([r for r in data["check_runs"] if isinstance(r, dict) and r.get("head_sha") == sha],
                               (("name", "name", 160), ("status", "status", 32), ("conclusion", "conclusion", 48)), 2400, text)
            if isinstance(data.get("total_count"), int):
                ci["total"] = data["total_count"]
        if isinstance(status, dict) and status.get("sha") == sha and status.get("total_count"):
            ci["commit_status"] = text(status.get("state"), 32)
        return ci if len(ci) > 1 else None

    def text(value, limit):
        return _bounded_text(value, limit, source._token)

    files, (increment, scope), ci, *comments = await asyncio.gather(
        file_pages(), delta(), checks(), *(latest(path) for path in comment_paths.values()))
    candidates = increment if increment is not None else files
    file_keys = ("filename", "previous_filename", "patch") if github else ("new_path", "old_path", "diff")
    patches, tiers, index_only = _review_patches(candidates, *file_keys, source._token, expanded=expanded)
    index = []
    legacy_index_budget = 5000
    for row in files or []:
        entry = {name: text(row.get(field), limit) for name, field, limit in file_fields if row.get(field) is not None}
        if github:
            entry.update({k: row[k] for k in ("additions", "deletions") if type(row.get(k)) is int})
        if not expanded:
            legacy_index_budget -= _evidence_size(entry) + 2
            if legacy_index_budget < 0:
                break
        index.append(entry)
    comment_rows, comment_coverage = {}, {}
    for kind, (rows, all_pages) in zip(comment_paths, comments, strict=True):
        comment_rows[kind], comment_coverage[kind] = _comment_rows(
            rows, ref, 10000 if expanded else 1600, source._token,
            body_limit=3200 if expanded else 1200, all_pages=all_pages,
        )
    return {
        "metadata": {
            "ref": text(ref.key, 512), "url": text(ref.web_url, 720), "title": text(snap.title, 300),
            "head_repo": text(snap.head_repo, 200), "author": text(snap.author, 128), "state": text(snap.state, 32),
            "head": text(snap.head_branch, 160), "base": text(snap.base_branch, 160),
            "base_sha": snap.base_sha, "default_branch": text(snap.default_branch, 160), "private": snap.private,
            "head_sha": text(sha, 64), "diff_stat": snap.diff_stat(), "body": text(snap.body, 1400),
            "merged_at": text(snap.merged_at, 64), "updated_at": text(snap.updated_at, 64),
        },
        "files": index if files is not None else None,
        "ci": ci,
        "comments": comment_rows,
        "diff": patches if candidates is not None else None,
        "coverage": {"diff_scope": scope, "from": text((context or {}).get("prev_sha"), 64) if scope == "compare" else None,
                     "indexed": len(index), "index_complete": len(index) == snap.changed_files if files is not None else False,
                     "patched": len(patches), "comments": comment_coverage,
                     "diff_tiers": tiers, "generated_index_only": index_only,
                     "note": "Fetched patches prioritized by tier: 0 boundary, 1 source, 2 tests, 3 docs. "
                             "Tier counts cover eligible fetched patches; generated files are index-only. "
                             "Absent or partial patches are not proof of no change."},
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
        self._identity: dict[str, str] = {}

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

    def _remember_identity(self, data):
        if not isinstance(data, dict) or not (username := str(data.get("username") or "").strip()):
            return ""
        self._identity = {key: str(data.get(key) or "").strip().lower()
                          for key in ("username", "name", "email", "commit_email")}
        return username

    async def probe_identity(self) -> str:
        data, _ = await self._get("user")
        return self._remember_identity(data)

    async def fetch_commit_author(self, ref: WorkRef, sha: str) -> str:
        if not _SHA.fullmatch(sha):
            return ""
        # A configured username can bypass the usual identity probe.
        if not self._identity:
            user, _ = await _optional(self, "user")
            if not self._remember_identity(user):
                return ""
        data, _ = await _optional(self, f"projects/{_project_path(ref.repo)}/repository/commits/{sha}")
        if not isinstance(data, dict):
            return ""
        name = str(data.get("author_name") or "").strip().lower()
        email = str(data.get("author_email") or data.get("committer_email") or "").strip().lower()
        if ((email and email in (self._identity.get("email"), self._identity.get("commit_email")))
                or (name and name in (self._identity.get("name"), self._identity.get("username")))):
            return self._identity.get("username", "")
        return name or email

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

    async def fetch_item(self, ref: WorkRef, *, project_metadata: bool = False) -> ItemSnapshot:
        encoded = _project_path(ref.repo)
        seg = "merge_requests" if ref.kind == "mr" else "issues"
        path = f"projects/{encoded}/{seg}/{ref.iid}"
        project = {}
        if project_metadata and ref.kind == "mr":
            # Enrich reviews only; don't add a project request on every polling tick.
            # Use the configured target project path, never the source project or MR text.
            (data, _), (project_data, _) = await asyncio.gather(
                self._get(path), _optional(self, f"projects/{encoded}"),
            )
            project = _object(project_data)
        else:
            data, _ = await self._get(path)
        visibility = project.get("visibility")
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
            # GitLab calls the merge base base_sha and the target commit start_sha.
            base_sha=_base_sha(_object(data.get("diff_refs")).get("start_sha"), self._token),
            default_branch=project["default_branch"] if isinstance(project.get("default_branch"), str) else "",
            private=visibility != "public" if isinstance(visibility, str) and visibility else None,
            # GitLab can return e.g. "1000+"; do not report it as an exact count.
            additions=data.get("additions"),
            deletions=data.get("deletions"),
            changed_files=int(count) if (count := str(data.get("changes_count", ""))).isascii()
            and count.isdigit() and len(count) <= 9 else None,
            body=str(data.get("description") or ""),
            merged_at=str(data.get("merged_at") or ""),
        )

    async def fetch_review_context(self, ref: WorkRef, context=None) -> dict:
        path = f"projects/{_project_path(ref.repo)}/merge_requests/{ref.iid}"
        return await _review_context(self, ref, f"{path}/diffs", (
            ("path", "new_path", 240), ("previous_path", "old_path", 240),
        ), {"notes": f"{path}/notes"}, context)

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
        return _github_login(data.get("login"), self._token) if isinstance(data, dict) else ""

    async def fetch_commit_author(self, ref: WorkRef, sha: str) -> str:
        if not _SHA.fullmatch(sha):
            return ""
        data, _ = await _optional(self, f"repos/{ref.repo}/commits/{sha}")
        if not isinstance(data, dict):
            return ""
        return str((data.get("author") or {}).get("login") or (data.get("committer") or {}).get("login") or "")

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
            action = str(row.get("reason") or "")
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
                    action=action,
                    ref=ref,
                    author="",
                    title=str(subject.get("title") or ""),
                    body="",
                    created_at=str(row.get("updated_at") or ""),
                    url=ref.web_url,
                    object_only=action == "mention" and subject.get("latest_comment_url") == subj_url,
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
        base = _object(data.get("base"))
        base_repo = _object(base.get("repo"))
        private = base_repo.get("private")
        mergeable_state = str(data.get("mergeable_state") or "")
        unmergeable = data.get("mergeable") is False or mergeable_state == "dirty"
        sha = _evidence_text(head.get("sha") or "", self._token)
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
            head_repo=str((head.get("repo") or {}).get("full_name") or "") if self.base_url == "https://api.github.com" else "",
            base_branch=str(base.get("ref") or ""),
            base_sha=_base_sha(base.get("sha"), self._token),
            default_branch=base_repo["default_branch"] if isinstance(base_repo.get("default_branch"), str) else "",
            private=private if isinstance(private, bool) else None,
            additions=data.get("additions"),
            deletions=data.get("deletions"),
            changed_files=data.get("changed_files"),
            body=str(data.get("body") or ""),
            pipeline_status=pipeline_status,
            pipeline_id=pipeline_id,
            merge_commit_sha=str(data.get("merge_commit_sha") or ""),
            merged_at=str(data.get("merged_at") or ""),
            draft=bool(data.get("draft")),
            unmergeable=unmergeable,
            user_notes_count=int(data.get("comments") or 0) + int(data.get("review_comments") or 0),
        )

    async def _activity_tail(self, path, *, reviews=False):
        # The lists are ordered by creation. An edit or a review submission can
        # appear on an earlier page, so a tail alone cannot prove coverage.
        params = {"per_page": 100, "page": 1}
        rows, headers = await _optional(self, path, params)
        if not isinstance(rows, list):
            return None, False
        last = _last_page(headers)
        if last > 1:
            tail, headers = await _optional(self, path, dict(params, page=last))
            if not isinstance(tail, list) or not tail or _has_next_page(headers):
                return None, False
            rows = rows + tail if last == 2 else tail
        elif _has_next_page(headers):
            return None, False
        activity = []
        for row in rows:
            if not isinstance(row, dict):
                return None, False
            if reviews and row.get("state") == "PENDING":
                continue
            at = parse_timestamp(row.get("submitted_at" if reviews else "created_at"))
            if at is None:
                return None, False
            if not reviews and row.get("updated_at") is not None:
                updated_at = parse_timestamp(row["updated_at"])
                if updated_at is None:
                    return None, False
                at = max(at, updated_at)
            user = row.get("user")
            login = _github_login(user.get("login"), self._token) if isinstance(user, dict) else ""
            activity.append((at, login, row))
        return activity, last <= 2

    async def fetch_pr_activity(
        self, ref: WorkRef, head_sha: str, me: str, *,
        since: datetime | None, seen_at_boundary: list[str], notified_at: datetime,
    ) -> tuple[dict, bool, list[str]]:
        """Return bounded facts and proof that the notification only reflects own activity."""
        path = f"repos/{ref.repo}/pulls/{ref.iid}"
        buckets = await asyncio.gather(
            self._activity_tail(f"repos/{ref.repo}/issues/{ref.iid}/comments"),
            self._activity_tail(f"{path}/comments"),
            self._activity_tail(f"{path}/reviews", reviews=True),
        )
        facts = {}
        reviews, all_reviews = buckets[-1]
        if me and head_sha and reviews is not None:
            head_sha = head_sha.lower()
            reviewed = any(login.lower() == me and str(row.get("commit_id") or "").lower() == head_sha
                           and row.get("state") != "DISMISSED" for _, login, row in reviews)
            if reviewed or all_reviews:
                facts["self_reviewed_head"] = reviewed
        if any(rows is None or (not complete and not rows) for rows, complete in buckets):
            return facts, False, []
        activity = [(at, login, f"{index}:{row['id']}" if type(row.get("id")) is int else "")
                    for index, (rows, _) in enumerate(buckets) for at, login, row in rows]
        if not activity:
            return facts, False, []
        boundary = sorted({key for at, _, key in activity if at == notified_at and key})[:32]
        latest = max(at for at, _, _ in activity)
        authors = {login.lower(): login for at, login, _ in activity if at == latest}
        if len(authors) == 1 and (login := next(iter(authors.values()))):
            facts["latest_activity_author"] = login
            if me:
                facts["latest_activity_is_self"] = login.lower() == me
        facts["latest_activity_at"] = latest.astimezone(UTC).isoformat()
        if since is None or latest != notified_at or not facts.get("latest_activity_is_self"):
            return facts, False, boundary
        covered = all(complete for _, complete in buckets)
        # Timestamps are only second-resolution. Ignore previously observed IDs
        # at the boundary, not a different actor's new activity in that second.
        only_self = all(login.lower() == me or at < since or (at == since and key in seen_at_boundary)
                        for at, login, key in activity)
        return facts, covered and only_self, boundary

    async def fetch_review_context(self, ref: WorkRef, context=None) -> dict:
        path = f"repos/{ref.repo}/pulls/{ref.iid}"
        return await _review_context(self, ref, f"{path}/files", (
            ("path", "filename", 240), ("previous_path", "previous_filename", 240), ("status", "status", 32),
        ), {"discussion": f"repos/{ref.repo}/issues/{ref.iid}/comments",
            "inline": f"{path}/comments", "reviews": f"{path}/reviews"}, context)

    async def compare_files(self, ref, prev, head):
        if not all(isinstance(v, str) and _SHA.fullmatch(v) for v in (prev, head)):
            return None
        data, _ = await _optional(self, f"repos/{ref.repo}/compare/{prev}...{head}", {"per_page": 1})
        if isinstance(data, dict) and data.get("status") == "ahead":
            rows = data.get("files")
            # GitHub caps the comparison at 300 paths and has no file continuation.
            if isinstance(rows, list) and 0 < len(rows) < 300:
                return rows
        return None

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
        end = _last_page(headers)
        collected = list(first)
        if end > 1:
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
