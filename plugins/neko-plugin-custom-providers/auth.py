"""Resolve credentials at request time, never into provider configuration."""

from urllib.parse import urlsplit

from neko_plugin_sdk import read_credential_env, validate_http_header


def headers(entry, vault):
    auth = entry["auth"]
    result = dict(entry.get("custom_headers", {}))
    for name, ref in entry.get("custom_header_secrets", {}).items():
        value = vault.get(ref)
        if not value:
            raise ValueError("缺少请求头凭证")
        result[name] = validate_http_header(name, value)
    if auth["type"] == "api_key":
        value = vault.get(auth["secret_name"]) if auth.get("secret_name") else None
        if not value and auth.get("env_var"):
            value = read_credential_env(auth["env_var"])
            if value:
                vault.register_redaction(f"auth:{entry['id']}", [value])
        if not value:
            raise ValueError("缺少 API 凭证")
        name = auth.get("header_name") or (
            "x-api-key"
            if entry["protocol"] == "anthropic-messages"
            else "Authorization"
        )
        result[name] = validate_http_header(
            name,
            auth.get("header_prefix", "" if name.lower() == "x-api-key" else "Bearer ")
            + value,
        )
    if entry["protocol"] == "anthropic-messages":
        result["anthropic-version"] = validate_http_header(
            "anthropic-version",
            entry["protocol_options"].get("anthropic_version", "2023-06-01"),
        )
    return result


def network_options(entry):
    loopback = urlsplit(entry["base_url"]).hostname in {"localhost", "127.0.0.1", "::1"}
    return {
        "allow_loopback": loopback,
        "allow_private": not loopback,
        # The host must also explicitly enable proxy use, and does so only for public HTTPS.
        "allow_env_proxy": not loopback,
    }
