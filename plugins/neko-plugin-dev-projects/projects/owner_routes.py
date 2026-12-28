"""Project owner targets. Only expose the pair submitted to the host."""

from fastapi import HTTPException

from . import host

# The SDK does not advertise tool support for third-party providers.
BUILTINS = {"codex", "deepseek", "ollama"}
BLOCKED = {"agy", "claude", "dsh"}
UNKNOWN = "模型目录暂不可验证，已保留设置，请稍后重试。"
OFFLINE = "项目指定模型已下线或不兼容，已保留设置，请重新选择或恢复跟随全局。"


def directory():
    try:
        routes = host.ctx.runtime.available_routes()
        if not isinstance(routes, dict) or any(
            not isinstance(models, (list, tuple))
            or any(not isinstance(model, str) or not model.strip() for model in models)
            for models in routes.values()
        ):
            return None
        return routes
    except Exception:
        return None


def catalog(routes):
    return dict(
        items=[
            dict(provider=provider, model=model, label=model)
            for provider, models in (routes or {}).items()
            if provider in BUILTINS
            for model in dict.fromkeys(models)
            if len(model) <= 1024
        ],
        catalog_error=UNKNOWN if routes is None else None,
    )


def target(route):
    return dict(provider=route["provider"], model=route["model"])


def resolve_override(route, routes):
    if routes is None:
        raise HTTPException(503, UNKNOWN)
    if route["provider"] not in BUILTINS or route["model"] not in routes.get(
        route["provider"], ()
    ):
        raise HTTPException(422, OFFLINE)
    try:
        result = host.ctx.runtime.resolve_route("review", **route)
        resolved = target(result)
    except Exception as exc:
        raise HTTPException(
            503, "项目指定模型暂时无法解析，已保留设置，请稍后重试。"
        ) from exc
    if resolved != route:
        raise HTTPException(422, OFFLINE)
    return result


def resolve_turn(preference):
    if route := preference["override"]:
        return resolve_override(route, directory())
    return host.ctx.runtime.resolve_route("review")


def describe(preference):
    routes = directory()
    try:
        default = target(host.ctx.runtime.resolve_route("review"))
    except Exception:
        default = None
    if not default or default["provider"] in BLOCKED:
        global_status = "unavailable"
    elif routes is None:
        global_status = "unknown"
    elif default["model"] not in routes.get(default["provider"], ()):
        global_status = "unavailable"
    else:
        global_status = "available" if default["provider"] in BUILTINS else "unknown"

    override = preference["override"]
    status = global_status
    error = {
        "unknown": "全局默认模型暂不可验证。",
        "unavailable": "全局默认模型不可用，请检查全局配置。",
    }.get(status)
    if override:
        try:
            resolve_override(override, routes)
            status, error = "available", None
        except HTTPException as exc:
            status = "unknown" if exc.status_code == 503 else "unavailable"
            error = exc.detail
    return dict(
        **preference,
        **catalog(routes),
        mode="project" if override else "global",
        global_default=default,
        global_availability=global_status,
        resolved=override or default,
        availability=status,
        error=error,
    )
