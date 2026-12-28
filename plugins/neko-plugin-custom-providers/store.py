"""Declarative multi-instance configuration. Credentials must be vault references."""

import json
import re
from pathlib import Path

from neko_plugin_sdk import (
    BUILTIN_PROVIDER_IDS,
    PROVIDER_ID_RE,
    atomic_write_text,
    read_credential_env,
    read_provider_catalog,
    redact,
    validate_http_header,
    validate_provider_endpoint,
)

from .discovery import descriptors, model_filter

PROTOCOLS = (
    "openai-chat",
    "openai-responses",
    "anthropic-messages",
    "codex-cli-profile",
)


def fields(raw, allowed):
    if not isinstance(raw, dict) or raw.keys() - set(allowed.split()):
        raise ValueError("unknown configuration field")
    return dict(raw)


def validate(raw, config):
    try:
        return _validate(raw, config)
    except (KeyError, TypeError, AttributeError, OSError) as exc:
        raise ValueError("missing or invalid configuration field") from exc


def _validate(raw, config):
    e = fields(
        raw,
        "id enabled display_name tagline badge_color protocol base_url allow_main_chat allow_subtasks supports_auxiliary timeout_sec auth custom_headers custom_header_secrets model_discovery protocol_options",
    )
    encoded = json.dumps(raw, ensure_ascii=False)
    if redact(encoded) != encoded:
        raise ValueError("credentials must be stored in the vault")
    pid = e["id"]
    if (
        not PROVIDER_ID_RE.fullmatch(pid)
        or pid in BUILTIN_PROVIDER_IDS
        or e["protocol"] not in PROTOCOLS
    ):
        raise ValueError("invalid provider ID or protocol")
    e["base_url"] = validate_provider_endpoint(e["base_url"])
    if e["base_url"].startswith("http:") and not config.get(
        "allow_loopback_http", True
    ):
        raise ValueError("loopback HTTP is disabled")
    for k in ("display_name", "tagline"):
        if not isinstance(e.get(k, ""), str) or len(e.get(k, "")) > 160:
            raise ValueError("invalid label")
    for k in ("enabled", "allow_main_chat", "allow_subtasks", "supports_auxiliary"):
        if type(e.get(k, True)) is not bool:
            raise ValueError("expected boolean")
    if "badge_color" in e and not re.fullmatch(r"#[0-9a-fA-F]{6}", e["badge_color"]):
        raise ValueError("invalid badge color")
    if (
        type(e.get("timeout_sec", config.get("default_timeout_sec", 180))) is not int
        or not 1 <= e.get("timeout_sec", config.get("default_timeout_sec", 180)) <= 600
    ):
        raise ValueError("invalid request timeout")
    auth = e["auth"] = fields(
        e.get("auth", {"type": "none"}),
        "type secret_name env_var header_name header_prefix",
    )
    if auth["type"] not in ("none", "api_key", "custom_headers"):
        raise ValueError("invalid auth type")
    validate_http_header(
        auth.get("header_name", "Authorization"),
        auth.get("header_prefix", "") + "value",
    )
    if auth["type"] != "api_key" and (auth.get("secret_name") or auth.get("env_var")):
        raise ValueError("unexpected API credential reference")
    if auth.get("env_var"):
        read_credential_env(auth["env_var"])
    names = [
        k.lower()
        for k in (*e.get("custom_headers", {}), *e.get("custom_header_secrets", {}))
    ]
    if auth["type"] == "api_key":
        names.append(
            auth.get(
                "header_name",
                "x-api-key"
                if e["protocol"] == "anthropic-messages"
                else "authorization",
            ).lower()
        )
    if len(set(names)) != len(names):
        raise ValueError("duplicate header")
    for k, v in e.get("custom_headers", {}).items():
        validate_http_header(k, v, public=True)
    for k, v in e.get("custom_header_secrets", {}).items():
        validate_http_header(k, v)
    for ref in [auth.get("secret_name"), *e.get("custom_header_secrets", {}).values()]:
        if ref and not re.fullmatch(
            "provider_" + re.escape(pid) + r"_[A-Za-z0-9_-]{1,48}", ref
        ):
            raise ValueError("credential reference outside provider namespace")
    d = e["model_discovery"] = fields(
        e["model_discovery"],
        "mode endpoint_path catalog_file static_models include_regex exclude_regex default_model cache_ttl_sec",
    )
    if (
        type(d.get("cache_ttl_sec", 60)) is not int
        or not 1 <= d.get("cache_ttl_sec", 60) <= 3600
    ):
        raise ValueError("invalid refresh interval")
    for k in ("include_regex", "exclude_regex"):
        pattern = d.get(k, "")
        if len(pattern) > 128:
            raise ValueError("filter too long")
        model_filter(pattern)
    if d.get("default_model") and not re.fullmatch(
        r"[\w./:-]{1,160}", d["default_model"]
    ):
        raise ValueError("invalid default model")
    if ".." in d.get("endpoint_path", "").split("/"):
        raise ValueError("invalid discovery path")
    if d["mode"] == "catalog_file":
        descriptors(read_provider_catalog(d["catalog_file"]), d)
    elif d["mode"] == "static_list":
        descriptors(d["static_models"], d)
    elif d["mode"] != "models_endpoint" or not re.fullmatch(
        r"/(?:[\w.-]+/)*[\w.-]+", d.get("endpoint_path", "/models")
    ):
        raise ValueError("invalid discovery configuration")
    e["protocol_options"] = fields(
        e.get("protocol_options", {}),
        "wire_api anthropic_version default_max_tokens supports_tools supports_vision supports_web_search request_max_retries stream_max_retries",
    )
    opts = e["protocol_options"]
    if opts.get("wire_api", "responses") not in ("responses", "chat"):
        raise ValueError("invalid wire API")
    if any(
        type(opts.get(k, 1)) is not int or not 0 <= opts.get(k, 1) <= 10
        for k in ("request_max_retries", "stream_max_retries")
    ):
        raise ValueError("invalid retry limit")
    if (
        type(opts.get("default_max_tokens", 4096)) is not int
        or not 1 <= opts.get("default_max_tokens", 4096) <= 1000000
    ):
        raise ValueError("invalid output token limit")
    if any(
        type(opts.get(k, False)) is not bool
        for k in ("supports_tools", "supports_vision", "supports_web_search")
    ):
        raise ValueError("invalid capability")
    if auth["type"] == "api_key" and not (
        auth.get("secret_name") or auth.get("env_var")
    ):
        raise ValueError("missing credential reference")
    return e


class Store:
    def __init__(self, ctx):
        self.ctx = ctx
        self.path = Path(ctx.data_dir) / "providers.json"

    def load(self):
        if self.path.is_symlink():
            raise ValueError("invalid provider store")
        return (
            self.check(json.loads(self.path.read_text())) if self.path.exists() else {}
        )

    def check(self, entries, *, config=None):
        if not isinstance(entries, list) or len(entries) > 16:
            raise ValueError("invalid provider list")
        config = self.ctx.config if config is None else config
        result = {e["id"]: e for e in (validate(raw, config) for raw in entries)}
        if len(result) != len(entries):
            raise ValueError("duplicate provider ID")
        return result

    def save(self, entries):
        result = self.check(entries)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_text(self.path, json.dumps(list(result.values()), ensure_ascii=False))
        return result
