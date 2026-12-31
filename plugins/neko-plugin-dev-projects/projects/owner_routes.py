"""Project owner targets. Only expose the pair submitted to the host."""

from fastapi import HTTPException

from . import host

# The general directory includes runners that older hosts cannot use as project owners.
_LEGACY_BLOCKED = {"agy", "claude", "copilot", "dsh"}
UNKNOWN = "模型目录暂不可验证，已保留设置，请稍后重试。"
OFFLINE = "项目指定模型已下线或不兼容，已保留设置，请重新选择或恢复跟随全局。"


def directory():
    try:
        port = host.ctx.runtime
        owner_routes = getattr(port, "available_owner_routes", None)
        if callable(owner_routes):
            routes = owner_routes()
            blocked = ()
        else:
            routes = port.available_routes()
            blocked = _LEGACY_BLOCKED
    except Exception:
        return None
    if not isinstance(routes, dict):
        return None
    return {
        provider: list(dict.fromkeys(
            model for model in models
            if isinstance(model, str) and model.strip() and len(model) <= 1024
        ))
        for provider, models in routes.items()
        if isinstance(provider, str) and provider.strip() and len(provider) <= 80
        and provider not in blocked and isinstance(models, (list, tuple))
    }


def catalog(routes):
    # Reasoning levels are optional. A capability lookup failure must not hide the model list.
    try:
        efforts = host.ctx.runtime.supported_efforts(routes) if routes else {}
    except Exception:
        efforts = {}
    return dict(
        items=[
            dict(provider=provider, model=model, label=model, efforts=efforts.get(provider, {}).get(model, []))
            for provider, models in (routes or {}).items()
            for model in models
        ],
        catalog_error=UNKNOWN if routes is None else None,
    )


def target(route):
    return dict(provider=route["provider"], model=route["model"])


def resolve_override(route, routes):
    if routes is None:
        raise HTTPException(503, UNKNOWN)
    if route["model"] not in routes.get(
        route["provider"], ()
    ):
        raise HTTPException(422, OFFLINE)
    try:
        result = host.ctx.runtime.resolve_route("review", **route)
        resolved = target(result)
    except (ValueError, LookupError) as exc:
        raise HTTPException(422, OFFLINE) from exc
    except HTTPException as exc:
        if exc.status_code in (400, 404, 409, 422):
            raise HTTPException(422, OFFLINE) from exc
        raise HTTPException(exc.status_code, UNKNOWN) from exc
    except OSError as exc:
        raise HTTPException(503, UNKNOWN) from exc
    except Exception as exc:
        raise HTTPException(500, UNKNOWN) from exc
    if route.get("effort") and result.get("effort") != route["effort"]:
        raise HTTPException(422, "该模型不支持所选推理强度，请重新选择。")
    if resolved != target(route):
        raise HTTPException(422, OFFLINE)
    return result


def resolve_turn(preference):
    if route := preference["override"]:
        return resolve_override(route, directory())
    return host.ctx.runtime.resolve_route("review")


def describe(preference):
    routes = directory()
    try:
        effective = host.ctx.runtime.resolve_route("review")
        default = target(effective)
    except Exception:
        default = None
    if not default:
        global_status = "unavailable"
    elif routes is None:
        global_status = "unknown"
    elif default["model"] not in routes.get(default["provider"], ()):
        global_status = "unavailable"
    else:
        global_status = "available"

    override = preference["override"]
    effort = effective.get("effort") if default else None
    status = global_status
    error = {
        "unknown": "全局默认模型暂不可验证。",
        "unavailable": "全局默认模型不可用，请检查全局配置。",
    }.get(status)
    if override:
        try:
            effort = resolve_override(override, routes).get("effort")
            status, error = "available", None
        except HTTPException as exc:
            status = "unknown" if exc.status_code >= 500 else "unavailable"
            error = exc.detail
    return dict(
        **preference,
        effective_effort=effort if not error else None,
        **catalog(routes),
        mode="project" if override else "global",
        global_default=default,
        global_availability=global_status,
        resolved=override or default,
        availability=status,
        error=error,
    )
