"""Resolve credentials at request time, never into provider configuration."""

from backend.plugins import secrets
from backend.runtime.provider_security import credential_env, header


def headers(entry, vault):
    auth = entry["auth"]
    result = dict(entry.get("custom_headers", {}))
    for name, ref in entry.get("custom_header_secrets", {}).items():
        value = vault.get(ref)
        if not value:
            raise ValueError("缺少请求头凭证")
        result[name] = header(name, value)
    if auth["type"] == "api_key":
        value = vault.get(auth["secret_name"]) if auth.get("secret_name") else None
        if not value and auth.get("env_var"):
            value = credential_env(auth["env_var"])
        if not value:
            raise ValueError("缺少 API 凭证")
        secrets.register("neko-plugin-custom-providers:auth:" + entry["id"], [value])
        name = auth.get("header_name") or (
            "x-api-key"
            if entry["protocol"] == "anthropic-messages"
            else "Authorization"
        )
        result[name] = header(
            name,
            auth.get("header_prefix", "" if name.lower() == "x-api-key" else "Bearer ")
            + value,
        )
    if entry["protocol"] == "anthropic-messages":
        result["anthropic-version"] = header(
            "anthropic-version",
            entry["protocol_options"].get("anthropic_version", "2023-06-01"),
        )
    return result
