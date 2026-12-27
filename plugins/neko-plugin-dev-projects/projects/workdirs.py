"""Small, on-demand directory observations. Do not return file contents or change branches."""

import os
import subprocess
from pathlib import Path

from fastapi import HTTPException

from neko_plugin_sdk import redact_secret_fields, redact_secrets

from . import store


def _git(path, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="",
               GIT_NO_LAZY_FETCH="1", GIT_CEILING_DIRECTORIES=str(path.parent))
    return subprocess.check_output(
        ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args],
        env=env, cwd=path, timeout=2, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        text=True, errors="replace",
    ).splitlines()


def _repository(path, *, focused):
    item = {"workdir": str(path)}
    try:
        if _git(path, "rev-parse", "--show-toplevel") != [str(path)]:
            raise ValueError
        rows = _git(path, "status", "--porcelain=v2", "--branch", "--no-ahead-behind",
                    "--ignore-submodules=all", "--untracked-files=normal")
        fields = dict(row[2:].split(" ", 1) for row in rows if row.startswith("# "))
        branch, sha = fields["branch.head"], fields["branch.oid"]
        item.update(branch=None if branch == "(detached)" else branch,
                    head=None if sha == "(initial)" else sha,
                    dirty=any(not r.startswith("# ") for r in rows))
        if focused:
            branches = _git(path, "for-each-ref", "--count=21", "--sort=-committerdate",
                            "--format=%(refname:strip=2)", "refs/heads/")
            item.update(branches=branches[:20], more_branches=len(branches) > 20)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        item["error"] = "无法核实仓库状态，请检查目录和 Git 环境"
    return item


def inspect(pid, workdir):
    project = store.read(pid)
    if not isinstance(workdir, str) or not workdir.strip():
        raise HTTPException(422, "请提供工作目录")
    path = Path(workdir)
    if not path.is_absolute() or not any(path.is_relative_to(d) for d in project["workdirs"]):
        raise HTTPException(403, "请在项目关联的目录内查询")
    if ".." in path.parts or ".git" in path.parts or str(path) != store.local_directory(workdir):
        raise HTTPException(403, "请选择真实的项目目录")
    # Inspect one level only. Descend into a named folder on a subsequent request.
    try:
        children = sorted(
            child for child in path.iterdir()
            if not child.name.startswith(".") and not child.is_symlink()
            and child.is_dir() and redact_secrets(child.name) == child.name
        )
    except OSError as exc:
        raise HTTPException(422, "无法读取工作目录") from exc
    repos, folders = [], []
    for entry in [path, *children]:
        marker = entry / ".git"
        if len(repos) < 8 and not marker.is_symlink() and marker.exists():
            repos.append(_repository(entry, focused=entry == path))
        elif entry != path and len(folders) < 24:
            folders.append(entry.name)
    return redact_secret_fields(dict(
        project_id=pid, workdir=str(path), repositories=repos, folders=folders,
        truncated=len(children) > len(folders) + sum(r["workdir"] != str(path) for r in repos),
    ))
