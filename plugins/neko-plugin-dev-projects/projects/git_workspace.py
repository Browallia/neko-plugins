"""Local Git only. Never switch the user's checkout or merge a moving branch."""

import logging
import os
import re
import subprocess
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path
from threading import Lock, Timer
from time import monotonic

from fastapi import HTTPException

from neko_plugin_sdk import redact_secrets

from . import host

MAX_DIFF = 128 * 1024
DIFF = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames")
logger = logging.getLogger(__name__)


def require(ok, message="工作区或路径无效", status=422):
    if not ok:
        raise HTTPException(status, message)


def git(repo, *args, bounded=False, codes=(0,)):
    command = [
        "git",
        "--literal-pathspecs",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "color.ui=false",
        *args,
    ]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1"
    )
    try:
        with subprocess.Popen(
            command,
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as proc:
            try:
                if bounded:
                    watchdog = Timer(30, proc.kill)
                    watchdog.start()
                    try:
                        output = proc.stdout.read(MAX_DIFF + 1)
                    finally:
                        watchdog.cancel()
                    if len(output) > MAX_DIFF:
                        proc.kill()
                        return output.decode("utf-8", "replace")
                else:
                    output, _ = proc.communicate(timeout=30)
                require(
                    proc.wait(timeout=30) in codes,
                    "Git 操作失败，请检查分支和工作区",
                    409,
                )
                return output.decode("utf-8", "replace" if bounded else "strict")
            finally:
                if proc.poll() is None:
                    proc.kill()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(422, "无法读取本地 Git 工作区") from exc


def resolved(path):
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(422, "路径无法解析") from exc


def root(path):
    require(path.is_absolute() and path.is_dir() and resolved(path) == path)
    require(git(path, "rev-parse", "--show-toplevel").rstrip("\n") == str(path))
    return path


def head(repo, branch):
    return git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()


def local_directory(repo_path):
    path = Path(repo_path)
    require(path.is_absolute() and ".." not in path.parts and "\0" not in repo_path)
    repo = resolved(path)
    require(repo.is_dir() and redact_secrets(str(repo)) == str(repo))
    return repo


def create(repo_path, default_branch, integration, cleanup: ExitStack):
    repo = local_directory(repo_path)
    if not (repo / ".git").exists():
        require(not default_branch, "伞形目录不能指定项目基线分支")
        return repo, ""
    root(repo)
    if not default_branch:
        branches = git(
            repo, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()
        branches = [
            b for b in branches if not b.startswith(("neko/proj/", "neko/slot/"))
        ]
        require(len(branches) == 1, "请明确指定基线分支或提交 SHA")
        default_branch = branches[0]
    require(redact_secrets(default_branch) == default_branch)
    if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", default_branch):
        base = git(repo, "rev-parse", "--verify", default_branch + "^{commit}").strip()
    else:
        git(repo, "check-ref-format", "refs/heads/" + default_branch)
        base = head(repo, default_branch)
    ref = "refs/heads/" + integration
    git(repo, "update-ref", ref, base, "")
    cleanup.callback(git, repo, "update-ref", "-d", ref, base)
    return repo, default_branch


def directory(project, slot):
    root = host.ctx.data_dir
    base = root / "workspaces"
    parent = base / project["id"]
    path = parent / slot["slot_id"]
    require(parent.parent == base and path.parent == parent and resolved(path) == path)
    require(redact_secrets(str(path)) == str(path))
    return path


def slot_repo(project, slot):
    return Path(slot.get("repo_path") or project["repo_path"])


def integration(project, slot):
    name = slot.get("integration_branch") or project["integration_branch"]
    require(name and name != slot.get("branch"), "需要独立的集成分支")
    return name


def _list_worktrees(repo):
    # Use NUL separation so quoted paths and embedded newlines stay unambiguous.
    for entry in git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = dict(line.partition(" ")[::2] for line in entry.split("\0") if line)
        if "branch" in fields:
            yield fields["worktree"], fields["branch"]


@dataclass
class _Registration:
    lock: Lock = field(default_factory=Lock)
    expires: float = 0
    entries: tuple = ()


@lru_cache(maxsize=64)
def _registration(repo, mtime_ns):
    # Parallel slots in one repository share a single cold lookup.
    return _Registration()


def registered(repo):
    worktrees = Path(repo) / ".git" / "worktrees"
    try:
        cached = _registration(repo, worktrees.stat().st_mtime_ns)
    except OSError:
        # A linked checkout may have a .git file instead of a directory.
        return tuple(_list_worktrees(repo))
    with cached.lock:
        if monotonic() >= cached.expires:
            cached.entries = tuple(_list_worktrees(repo))
            cached.expires = monotonic() + 1
        return cached.entries


def external_path(repo, name, branch, *, fresh=False):
    path = local_directory(name)
    require(str(path) == name and path != repo, "工作树路径无效")
    entries = _list_worktrees(repo) if fresh else registered(repo)
    refs = [ref for cwd, ref in entries if cwd == name]
    require(
        len(refs) == 1 and refs[0].startswith("refs/heads/"), "工作树未在目标仓库注册"
    )
    actual = refs[0].removeprefix("refs/heads/")
    require(
        (not branch or branch == actual) and redact_secrets(actual) == actual,
        "工作树分支不匹配",
    )
    return path, actual


def forge_origin(url):
    """Extract only public coordinates, never the remote's userinfo or query."""
    match = re.fullmatch(
        r"(?:(?P<scheme>https?|ssh)://(?:[^/?#\s]*@)?(?P<host>[\w.-]+)"
        r"(?P<port>:\d+)?/|(?:[\w.-]+@)?(?P<scp>[\w.-]+):)"
        r"(?P<repo>[\w.-]+(?:/[\w.-]+)+)/?(?:[?#]\S*)?",
        url,
    )
    if not match:
        return None
    hostname = (match["host"] or match["scp"]).lower()
    repo = match["repo"].removesuffix(".git")
    if any(part in ("", ".", "..") for part in repo.split("/")):
        return None
    if redact_secrets(repo) != repo or redact_secrets(hostname) != hostname:
        return None
    forge = "github" if "github" in hostname.split(".") else "gitlab"
    if hostname == "ssh.github.com":
        hostname = "github.com"
    if match["scheme"] in ("http", "https") and match["port"]:
        hostname += match["port"]
    return dict(forge=forge, host=hostname, repo=repo)


def feature_branch(branch):
    name = (branch or "").lower()
    return (
        name not in {"", "main", "master", "develop", "head"}
        and not name.startswith("release/")
        and redact_secrets(branch) == branch
    )


def branch_watches(project, slot, *, snapshot_checked=False):
    branch = slot.get("branch")
    tree = slot.get("worktree_path")
    if slot["workspace"] != "worktree" or not tree or not feature_branch(branch):
        return
    if not (Path(tree) / ".git").is_file():
        return
    # Validate registration, back pointers and actual symbolic HEAD. Never
    # infer a branch from the shared project cwd or from stale Squad metadata.
    path = Path(tree) if snapshot_checked else workdir(project, slot)
    origin = forge_origin(git(path, "remote", "get-url", "origin").strip())
    if not origin:
        return
    yield dict(**origin, branch=branch)
    # A local alias can track a differently named branch even before fetch.
    upstream = git(
        path, "for-each-ref", "--format=%(upstream:remotename)%00%(upstream:remoteref)",
        "refs/heads/" + branch,
    ).rstrip("\n")
    remote, _, ref = upstream.partition("\0")
    if remote == "origin" and ref.startswith("refs/heads/"):
        name = ref.removeprefix("refs/heads/")
        if name != branch and feature_branch(name):
            yield dict(**origin, branch=name)


def prepare(project, slot, cleanup):
    if slot["workspace"] == "shared":
        return
    if slot["workspace"] == "worktree":
        repo = root(slot_repo(project, slot))
        target = integration(project, slot)
        git(repo, "check-ref-format", "refs/heads/" + target)
        base = head(repo, target)
        if slot["worktree_path"]:
            _, branch = external_path(repo, slot["worktree_path"], slot["branch"])
            require(branch != target, "不能接管集成工作树")
            slot.update(branch=branch, _external=True)
            path = workdir(project, slot)
            slot["_base"] = git(path, "merge-base", base, "HEAD").strip()
            sha, info = snapshot(project, slot)
            slot.update(info, _head=sha, _workspace_error=False)
            return
    path = directory(project, slot)
    require(not path.exists(), "槽位目录已存在", 409)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if slot["workspace"] == "scratch":
        path.mkdir(mode=0o700)
        cleanup.callback(path.rmdir)
    else:
        branch = f"neko/slot/{project['slug']}/{slot['slot_id']}"
        require(branch != target)
        git(repo, "worktree", "add", "-b", branch, str(path), base)
        cleanup.callback(git, repo, "update-ref", "-d", "refs/heads/" + branch, base)
        cleanup.callback(git, repo, "worktree", "remove", str(path))
        slot.update(branch=branch, _base=base, _head=base, _workspace_error=False)
    slot["worktree_path"] = str(path)


def workdir(project, slot):
    repo = slot_repo(project, slot or {})
    require(resolved(repo) == repo and repo.is_dir())
    if not slot or slot["workspace"] == "shared":
        if project["integration_branch"] and repo == Path(project["repo_path"]):
            root(repo)
        return repo
    if slot.get("_external"):
        require(
            slot.get("worktree_path") and slot.get("branch"), "缺少外部工作树或分支"
        )
        path, _ = external_path(root(repo), slot["worktree_path"], slot["branch"])
    else:
        path = directory(project, slot)
    require(str(path) == slot["worktree_path"] and path.is_dir())
    if slot["workspace"] == "worktree":
        if not slot.get("_external"):
            root(repo)
        dot = path / ".git"
        require(dot.is_file() and not dot.is_symlink())
        common = Path(
            git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        )
        try:
            require(dot.stat().st_size < 8192)
            pointer = dot.read_text().rstrip("\n")
            require(pointer.startswith("gitdir: "))
            admin = Path(pointer.removeprefix("gitdir: "))
            require(
                resolved(admin) == admin
                and admin.parent == resolved(common) / "worktrees"
            )
            back = admin / "gitdir"
            require(
                not back.is_symlink() and back.is_file() and back.stat().st_size < 8192
            )
            require(back.read_text().rstrip("\n") == str(dot))
            link = admin / "commondir"
            require(
                not link.is_symlink() and link.is_file() and link.stat().st_size < 8192
            )
            require(resolved(admin / link.read_text().strip()) == resolved(common))
        except (OSError, ValueError) as exc:
            raise HTTPException(422, "无效的 Git 工作区") from exc
        root(path)
        require(
            git(path, "symbolic-ref", "HEAD").strip() == "refs/heads/" + slot["branch"],
            "槽位分支已切换",
            409,
        )
    return path


def _drop_ref(repo, branch, sha):
    ref = "refs/heads/" + branch
    # Never detach a user's checkout or follow a symbolic ref into another branch.
    # Branch switches need not change the worktrees directory timestamp.
    require(all(other != ref for _, other in _list_worktrees(repo)))
    git(repo, "update-ref", "--no-deref", "-d", ref, sha)


def _remove_owned_tree(project, slot, path):
    def unreadable(error):
        raise error

    branch = f"neko/slot/{project['slug']}/{slot['slot_id']}"
    require(slot["workspace"] == "worktree" and slot["branch"] == branch)
    repo = slot_repo(project, slot)
    external_path(repo, str(path), branch, fresh=True)
    # The checkout can contain untracked artifacts. A nested repository,
    # however, is never part of the managed checkout.
    for parent, dirs, files in os.walk(path, onerror=unreadable):
        require(".git" not in dirs and (parent == str(path) or ".git" not in files))
    sha = head(repo, branch)
    git(repo, "worktree", "remove", "--force", str(path))
    _drop_ref(repo, branch, sha)


def cleanup_project(project):
    """After SQLite removal, leave any unverifiable or externally owned assets alone."""
    for slot in project["slots"]:
        if slot.get("_external") or not slot.get("worktree_path"):
            continue
        try:
            path = workdir(project, slot)
            if slot["workspace"] == "scratch":
                path.rmdir()
            else:
                _remove_owned_tree(project, slot, path)
            # The project directory can still hold other slots or user files.
            with suppress(OSError):
                path.parent.rmdir()
        except (HTTPException, OSError, ValueError):
            logger.warning(
                "Skipped workspace cleanup for %s/%s", project["id"], slot["slot_id"]
            )

    branch = "neko/proj/" + project["slug"]
    if "_source_revision" not in project and project["integration_branch"] == branch:
        try:
            repo = root(Path(project["repo_path"]))
            _drop_ref(repo, branch, head(repo, branch))
        except (HTTPException, OSError, ValueError):
            logger.warning("Skipped integration ref cleanup for %s", project["id"])


def validate_path(name):
    require(
        name
        and "\\" not in name
        and "\0" not in name
        and all(p.lower() not in ("", ".", "..", ".git") for p in name.split("/")),
        "必须使用仓库内相对路径",
    )


def matches(name, pattern):
    # A single * never crosses a directory boundary. ** consumes whole segments.
    parts = pattern.split("/")
    current = {0}
    for component in name.split("/"):
        following = set()
        for index in current:
            while index < len(parts) and parts[index] == "**":
                following.add(index)
                index += 1
            if index < len(parts) and fnmatchcase(component, parts[index]):
                following.add(index + 1)
        current = following
    return any(all(part == "**" for part in parts[i:]) for i in current)


def violations(slot, names):
    def included(name, key):
        return any(matches(name, pattern) for pattern in slot[key])

    return {
        "outside_touches": [
            n for n in names if slot["touches"] and not included(n, "touches")
        ],
        "forbid_violations": [n for n in names if included(n, "forbid")],
    }


def is_relay(name):
    return name == ".codex-squad" or name.startswith(".codex-squad/")


def stats(path, base, target=()):
    changes = git(path, *DIFF, "--name-status", "-z", base, *target, "--").split("\0")[
        :-1
    ]
    files = {}
    for status, name in zip(changes[::2], changes[1::2], strict=True):
        if is_relay(name):
            continue
        files[name] = dict(path=name, status=status, additions=0, deletions=0)
    for entry in git(path, *DIFF, "--numstat", "-z", base, *target, "--").split("\0")[
        :-1
    ]:
        added, removed, name = entry.split("\t", 2)
        if name in files and added.isdigit() and removed.isdigit():
            files[name].update(additions=int(added), deletions=int(removed))
    return files


def status(path):
    entries = git(
        path,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--no-renames",
        "--ignore-submodules=none",
    ).split("\0")[:-1]
    return [entry for entry in entries if not is_relay(entry[3:])]


def snapshot(project, slot):
    path = workdir(project, slot)
    sha = head(path, slot["branch"])
    git(path, "merge-base", "--is-ancestor", slot["_base"], sha)
    dirty = status(path)
    files = {}
    if dirty or sha != slot["_base"]:
        files = stats(path, slot["_base"], () if dirty else (sha,))
    for item in dirty:
        name = item[3:]
        files.setdefault(
            name, dict(path=name, status=item[:2].strip(), additions=0, deletions=0)
        )
    return sha, dict(
        changed_files=list(files.values()),
        dirty_count=len(dirty),
        **violations(slot, files),
    )


@dataclass(frozen=True)
class Merge:
    before: str
    sha: str
    commit: str
    files: list[str]
    info: dict


def plan_merge(project, slot):
    require(
        slot["workspace"] == "worktree" and not slot["read_only"], "只读槽位无法合流"
    )
    repo = slot_repo(project, slot)
    sha, info = snapshot(project, slot)
    require(
        not any(
            info[k] for k in ("dirty_count", "outside_touches", "forbid_violations")
        ),
        "槽位有未提交或越界改动",
        409,
    )
    branch = integration(project, slot)
    before = head(repo, branch)
    git(repo, "merge-base", "--is-ancestor", slot["_base"], before)
    tree = git(repo, "merge-tree", "--write-tree", before, sha).splitlines()[0]
    # Check the final tree as well: a parallel directory rename can redirect a change.
    files = stats(repo, before, (tree,))
    require(not any(violations(slot, files).values()), "合流结果越界", 409)
    commit = (
        sha
        if before == slot["_base"]
        else git(
            repo,
            "commit-tree",
            tree,
            "-p",
            before,
            "-p",
            sha,
            "-m",
            "Integrate " + slot["branch"],
        ).strip()
    )
    return Merge(before, sha, commit, list(files), info)


def integrate(project, slot, plan, cleanup):
    repo = slot_repo(project, slot)
    ref = "refs/heads/" + integration(project, slot)
    checkout = None
    for name, branch in _list_worktrees(repo):
        if branch == ref:
            require(
                name == slot.get("_integration_path") and checkout is None,
                "集成分支已被检出",
                409,
            )
            checkout = workdir(
                project,
                dict(
                    slot,
                    _external=True,
                    worktree_path=name,
                    branch=integration(project, slot),
                ),
            )
            require(not status(checkout), "集成工作树有未提交改动", 409)
    require(not status(workdir(project, slot)), "槽位有未提交改动", 409)
    require(head(repo, slot["branch"]) == plan.sha, "槽位分支已更新", 409)
    git(repo, "update-ref", ref, plan.commit, plan.before)
    cleanup.callback(git, repo, "update-ref", ref, plan.before, plan.commit)
    if checkout:
        # Two-tree read-tree refuses conflicting local changes. Never reset,
        # delete, or recreate a squad's existing integration checkout.
        git(checkout, "read-tree", "-u", "-m", plan.before, plan.commit)
        cleanup.callback(
            git, checkout, "read-tree", "-u", "-m", plan.commit, plan.before
        )


def redact_diff(data):
    # The full pass protects multiline private keys. A second pass sees the
    # original first character of each hunk line, including deleted assignments.
    lines = redact_secrets(data).split("\n")
    in_hunk = False
    for i, line in enumerate(lines):
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
        elif in_hunk and line.startswith(("+", "-", " ")):
            lines[i] = line[0] + redact_secrets(line[1:])
    return "\n".join(lines)


def diff(project, slot, name):
    require(slot["workspace"] == "worktree", "该槽位没有 Git 工作区")
    path = workdir(project, slot)
    validate_path(name)
    candidate = path / name
    require(
        resolved(candidate) == candidate
        and (not candidate.exists() or candidate.is_file())
    )
    require(redact_secrets(name) == name)
    untracked = git(
        path, "ls-files", "--others", "--exclude-standard", "-z", "--", name
    )
    if untracked:
        require(untracked == name + "\0" and candidate.is_file())
        data = git(
            path,
            *DIFF,
            "--no-index",
            "--",
            os.devnull,
            "./" + name,
            bounded=True,
            codes=(0, 1),
        )
    else:
        # Even literal Git pathspecs match deleted subtrees. Check the exact
        # filename before asking Git to emit any file contents.
        names = git(path, *DIFF, "--name-only", "-z", slot["_base"], "--", name)
        require(names in ("", name + "\0"), "只支持单个文件")
        data = git(path, *DIFF, slot["_base"], "--", name, bounded=True)
    truncated = len(data.encode()) > MAX_DIFF
    # Drop the partial last line, which could split a credential prefix.
    safe = redact_diff(data[: data.rfind("\n") + 1] if truncated else data).encode()
    return dict(
        path=name,
        slot_id=slot["slot_id"],
        diff=safe[:MAX_DIFF].decode(errors="ignore"),
        truncated=truncated or len(safe) > MAX_DIFF,
    )
