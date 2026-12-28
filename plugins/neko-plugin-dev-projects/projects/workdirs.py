"""Small, on-demand directory observations. Do not return file contents or change branches."""

from pathlib import Path

from fastapi import HTTPException

from neko_plugin_sdk import redact_secret_fields, redact_secrets

from . import host, store


def _repository(path, *, focused):
    try:
        facts = host.ctx.runtime.inspect_repository(path, branches=focused)
    except (OSError, ValueError):
        facts = {"error": "无法核实仓库状态，请检查目录和 Git 环境"}
    return {"workdir": str(path), **facts}


def inspect(pid, workdir):
    project = store.read(pid)
    if not isinstance(workdir, str) or not workdir.strip():
        raise HTTPException(422, "请提供工作目录")
    path = Path(workdir)
    if not path.is_absolute() or path.parent == path:
        raise HTTPException(403, "请指定具体的本机目录")
    if not any(path.is_relative_to(d) for d in project["workdirs"]) and not host.ctx.runtime.caller_has_input():
        raise HTTPException(403, "请在当前交办的会话中查询其他目录")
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
