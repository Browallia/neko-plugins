from backend.plugins.sdk import CodexProfileSpec


def profile(entry, models):
    opts, auth, discovery = (
        entry["protocol_options"],
        entry["auth"],
        entry["model_discovery"],
    )
    return CodexProfileSpec(
        profile_id=entry["id"],
        display_name=entry.get("display_name") or entry["id"],
        base_url=entry["base_url"],
        wire_api=opts.get("wire_api", "responses"),
        auth_mode="api_key" if auth["type"] == "api_key" else "none",
        api_key_secret_name=auth.get("secret_name"),
        api_key_env_var=auth.get("env_var"),
        custom_headers=entry.get("custom_headers", {}),
        header_secret_refs=entry.get("custom_header_secrets", {}),
        default_model=discovery.get("default_model")
        or next((m.id for m in models), ""),
        model_catalog_path=discovery.get("catalog_file")
        if discovery["mode"] == "catalog_file"
        else None,
        models=models,
        supports_web_search=opts.get("supports_web_search", False),
        request_max_retries=opts.get("request_max_retries", 1),
        stream_max_retries=opts.get("stream_max_retries", 1),
    )
