import json
import re
from functools import lru_cache

import httpx
from pydantic_core import SchemaValidator, core_schema

from backend.plugins.sdk import ModelDescriptor
from backend.runtime.provider_security import catalog

from .auth import headers


@lru_cache(maxsize=128)
def model_filter(pattern):
    # Use the host's linear-time Rust regex engine, including for user-supplied nested repeats.
    if not isinstance(pattern, str) or len(pattern) > 128:
        raise ValueError("invalid model filter")
    try:
        return SchemaValidator(
            core_schema.str_schema(pattern=pattern)
        ).isinstance_python
    except ValueError:
        raise ValueError("invalid model filter") from None


def descriptors(data, settings):
    if isinstance(data, dict):
        data = data.get("models", data.get("data"))
    if not isinstance(data, list):
        raise ValueError("invalid model catalog")
    include, exclude = (settings.get(k) for k in ("include_regex", "exclude_regex"))
    include = model_filter(include) if include else None
    exclude = model_filter(exclude) if exclude else None
    models = {}
    default = settings.get("default_model", "")
    for item in data:
        item = {"id": item} if isinstance(item, str) else item
        if not isinstance(item, dict) or item.get("visibility") == "hidden":
            continue
        mid = item.get("id") or item.get("slug")
        if not isinstance(mid, str) or not re.fullmatch(r"[\w./:-]{1,160}", mid):
            continue
        if include and not include(mid) or exclude and exclude(mid):
            continue
        efforts = tuple(
            e.get("effort") if isinstance(e, dict) else e
            for e in item.get(
                "supported_reasoning_levels", item.get("reasoning_efforts", [])
            )
        )
        efforts = tuple(
            e
            for e in efforts
            if isinstance(e, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", e)
        )
        window = item.get("context_window")
        models[mid] = ModelDescriptor(
            mid,
            item.get("display_name") or mid,
            efforts,
            window if type(window) is int and window > 0 else None,
            item.get("supports_web_search"),
            bool(item.get("supports_vision")),
            mid == default,
        )
    if default:
        return (
            models.pop(default, ModelDescriptor(default, default, is_default=True)),
            *models.values(),
        )
    return tuple(models.values())


async def discover(entry, vault):
    settings = entry["model_discovery"]
    if settings["mode"] == "models_endpoint":
        async with httpx.AsyncClient(
            timeout=5, trust_env=False, follow_redirects=False
        ) as client:
            async with client.stream(
                "GET",
                entry["base_url"] + settings.get("endpoint_path", "/models"),
                headers=headers(entry, vault),
            ) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 2 * 1024 * 1024:
                        raise ValueError("model catalog too large")
                    body.extend(chunk)
                data = json.loads(body)
    elif settings["mode"] == "catalog_file":
        data = catalog(settings["catalog_file"])
    else:
        data = settings["static_models"]
    return descriptors(data, settings)
