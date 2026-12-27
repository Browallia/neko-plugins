"""Configurable standard HTTP providers and host-managed Codex profiles."""

import asyncio
import json
import time
from functools import partial
from urllib.parse import urlsplit

from neko_plugin_sdk import (
    ActionResult,
    FunctionRuntimeAdapter,
    PluginBase,
    PluginHttpError,
    ProviderCapabilities,
    ProviderDescriptor,
    ProviderHealth,
    ViewPayload,
    redact,
    redact_secrets,
)

from . import auth, discovery
from .protocols import (
    anthropic_messages,
    codex_profile,
    common,
    openai_chat,
    openai_responses,
)
from .store import Store, validate

MODULES = {
    "openai-chat": openai_chat,
    "openai-responses": openai_responses,
    "anthropic-messages": anthropic_messages,
}


PROTOCOL_LABELS = {
    "openai-chat": "OpenAI 兼容（聊天接口）",
    "openai-responses": "OpenAI 兼容（响应接口）",
    "anthropic-messages": "Anthropic 兼容（消息接口）",
    "codex-cli-profile": "独立 Codex 配置",
}
STATUS_LABELS = {
    "ready": "正常",
    "disabled": "已停用",
    "unconfigured": "待配置",
    "degraded": "部分功能异常",
    "unavailable": "连接不可用",
}


class Provider:
    def __init__(self, ctx, entry):
        self.ctx, self.entry = ctx, entry
        self.refresh_interval = entry["model_discovery"].get(
            "cache_ttl_sec", ctx.config.get("model_cache_ttl_sec", 60)
        )
        self.timeout = entry.get(
            "timeout_sec", ctx.config.get("default_timeout_sec", 180)
        )
        self.models = ()
        self.probe_requested = False
        self.checked = 0
        self.status = "unconfigured"
        self.adapter = None

    def descriptor(self):
        e = self.entry
        native = e["protocol"] == "codex-cli-profile"
        opts = e["protocol_options"]
        caps = ProviderCapabilities(
            "codex_profile" if native else "api",
            supports_main_chat=e.get("allow_main_chat", True),
            supports_subtasks=e.get("allow_subtasks", True),
            supports_tools=opts.get("supports_tools", True),
            supports_vision=opts.get("supports_vision", False),
            supports_native_tools=native,
            supports_session_resume=native,
            supports_reasoning_effort=native or e["protocol"] == "openai-responses",
            supports_web_search=opts.get("supports_web_search", False),
        )
        return ProviderDescriptor(
            e["id"],
            e.get("display_name") or e["id"],
            e.get("tagline", ""),
            e["protocol"],
            caps,
            badge_color=e.get("badge_color", ""),
            default_model=e["model_discovery"].get("default_model", ""),
        )

    async def list_models(self):
        try:
            models = await discovery.discover(self.entry, self.ctx.secret_vault, self.ctx.http)
            if self.models and not models:
                raise ValueError("empty model refresh")
            if self.entry["protocol"] == "codex-cli-profile" and (
                models != self.models
                or self.adapter is None
                or self.status != "ready"
                or self.probe_requested
            ):
                self.probe_requested = False
                # The factory restores the same isolated home used by existing runners.
                self.adapter = self.ctx.codex_profiles.create_adapter(
                    codex_profile.profile(self.entry, models)
                )
        except Exception:
            self.status = "degraded"
            raise
        self.models = models
        self.checked = time.time()
        return models

    async def health_check(self):
        if self.entry["protocol"] == "codex-cli-profile":
            health = (
                await self.create_runner().probe_health()
                if self.models
                else ProviderHealth(False, "unconfigured")
            )
        else:
            try:
                hdr = auth.headers(self.entry, self.ctx.secret_vault)
                if (
                    self.probe_requested
                    and self.entry["model_discovery"]["mode"] != "models_endpoint"
                ):
                    response = await self.ctx.http.head(
                        self.entry["base_url"] + MODULES[self.entry["protocol"]].PATH,
                        headers=hdr,
                        timeout=4,
                        max_response_bytes=0,
                        **auth.network_options(self.entry),
                    )
                    # Generation routes often accept only POST. A 405 still establishes reachability.
                    if response.status_code not in (400, 404, 405, 501):
                        response.raise_for_status()
                health = ProviderHealth(
                    bool(self.models), "ready" if self.models else "unconfigured"
                )
            except PluginHttpError:
                health = ProviderHealth(False, "unavailable", "无法连接模型服务")
            except ValueError:
                health = ProviderHealth(False, "unconfigured", "请检查凭证", True)
            self.probe_requested = False
        self.status = health.status
        return health

    def create_runner(self):
        if self.adapter is None:
            if self.entry["protocol"] == "codex-cli-profile":
                raise ValueError("profile models have not been discovered")
            else:
                run = partial(
                    common.stream,
                    self.entry | {"timeout_sec": self.timeout},
                    self.ctx.secret_vault,
                    MODULES[self.entry["protocol"]],
                    self.ctx.http,
                )
                self.adapter = FunctionRuntimeAdapter(
                    self.entry["id"], run, self.health_check
                )
        return self.adapter

    async def aclose(self):
        # HTTP transport and Codex processes are owned by the host, not this instance.
        pass


class CustomProvidersPlugin(PluginBase):
    async def on_load(self):
        self.lock = asyncio.Lock()
        self.store = Store(self.ctx)
        self.entries = self.store.load()
        self.instances = {}

    async def get_runtime_providers(self):
        current = {}
        for pid, entry in self.entries.items():
            if entry.get("enabled", True):
                old = self.instances.get(pid)
                current[pid] = (
                    old
                    if old
                    and old.entry == entry
                    and old.timeout
                    == entry.get(
                        "timeout_sec", self.ctx.config.get("default_timeout_sec", 180)
                    )
                    and old.refresh_interval
                    == entry["model_discovery"].get(
                        "cache_ttl_sec", self.ctx.config.get("model_cache_ttl_sec", 60)
                    )
                    else Provider(self.ctx, entry)
                )
        self.instances = current
        return tuple(current.values())

    async def _save(self, entries):
        old = self.entries
        self.entries = self.store.save(entries)
        try:
            await self.ctx.notify_providers_changed()
        except Exception:
            self.entries = self.store.save(list(old.values()))
            await self.ctx.notify_providers_changed()
            raise
        for pid in old.keys() - self.entries.keys():
            for ref in [
                old[pid]["auth"].get("secret_name"),
                *old[pid].get("custom_header_secrets", {}).values(),
            ]:
                if ref:
                    await self.ctx.secret_vault.delete(ref)

    async def import_from_config(self):
        async with self.lock:
            entries = json.loads(self.ctx.config.get("quick_edit_json") or "[]")
            if not entries:
                cfg = self.ctx.config
                pid = cfg.get("wizard_id")
                if not (pid and cfg.get("wizard_url") and cfg.get("wizard_model")):
                    raise ValueError("请先填写服务简称、地址和模型名称，或填写高级设置里的批量配置")
                name = cfg.get("credential_name")
                wizard = {
                    "id": pid,
                    "base_url": cfg["wizard_url"],
                    "protocol": cfg["wizard_protocol"],
                    "model_discovery": {
                        "mode": "static_list",
                        "static_models": [cfg["wizard_model"]],
                    },
                    "auth": {"type": "api_key", "secret_name": name}
                    if name
                    else {"type": "none"},
                }
                entries = list((self.entries | {pid: wizard}).values())
            checked = self.store.check(entries)
            name, value = (
                self.ctx.config.get("credential_name"),
                self.ctx.secrets.get("credential_value"),
            )
            if name and value:
                refs = {
                    ref
                    for e in checked.values()
                    for ref in [
                        e["auth"].get("secret_name"),
                        *e.get("custom_header_secrets", {}).values(),
                    ]
                }
                if name not in refs:
                    raise ValueError("密钥备注名与模型配置中的密钥名称不一致")
                await self.ctx.secret_vault.set(name, value)
            await self._save(entries)
        return ActionResult(True, "已应用模型配置")

    def validate_config(self, config):
        for entry in getattr(self, "entries", {}).values():
            validate(entry, config)
        if draft := config.get("quick_edit_json"):
            Store(self.ctx).check(json.loads(draft), config=config)

    async def refresh_all_models(self):
        # Refresh through the registry so routing and diagnostics see the same snapshot.
        await asyncio.gather(
            *(self.ctx.refresh_runtime_provider(pid) for pid in self.instances)
        )
        return ActionResult(True, "刷新完成")

    async def _probe_provider(self, pid):
        provider = self.instances[pid]
        provider.probe_requested = True
        health = await self.ctx.refresh_runtime_provider(pid)
        if provider.entry["protocol"] == "codex-cli-profile" and provider.probe_requested:
            # The registry may have joined a refresh already probing the old adapter.
            health = await self.ctx.refresh_runtime_provider(pid)
        return health

    async def health_check_all(self):
        await asyncio.gather(*(self._probe_provider(pid) for pid in self.instances))
        return ActionResult(True, "刷新完成")

    def rows(self):
        return [
            dict(
                id=pid,
                protocol=e["protocol"],
                host=urlsplit(e["base_url"]).hostname,
                status=p.status if (p := self.instances.get(pid)) else "disabled",
                models=[m.id for m in p.models] if p else [],
                refreshed_at=p.checked if p else 0,
            )
            for pid, e in self.entries.items()
        ]

    async def invoke_tool(self, name, args):
        if name == "custom_provider_list":
            return {"ok": True, "providers": self.rows()}
        if name == "custom_provider_test":
            pid = args["id"]
            if pid not in self.instances:
                return {"ok": False}
            health = await self._probe_provider(pid)
            return {
                "ok": health.available,
                "status": health.status,
                "detail": redact_secrets(redact(health.detail)),
            }
        async with self.lock:
            entries = dict(self.entries)
            if name == "custom_provider_upsert":
                patch = args.get("entry")
                if not isinstance(patch, dict) or not isinstance(patch.get("id"), str):
                    raise ValueError("缺少执行器 ID")
                old = entries.get(patch["id"], {})
                entry = old | patch
                discovery = entry.get("model_discovery")
                if not isinstance(discovery, dict):
                    raise ValueError("缺少模型发现配置")
                previous = old.get("model_discovery", {})
                # Check file binding before validation opens a local catalog.
                if discovery.get("catalog_file") != previous.get("catalog_file"):
                    raise ValueError("请在插件设置页确认本地文件绑定")
                entry = validate(entry, self.ctx.config)
                protected = (
                    "base_url",
                    "protocol",
                    "auth",
                    "custom_headers",
                    "custom_header_secrets",
                )
                if (
                    entry["auth"]["type"] != "none"
                    or old.get("auth", {}).get("type", "none") != "none"
                    or entry.get("custom_header_secrets")
                    or old.get("custom_header_secrets")
                ) and (
                    any(entry.get(k) != old.get(k) for k in protected)
                    or discovery.get("endpoint_path", "/models")
                    != previous.get("endpoint_path", "/models")
                    or discovery["mode"] != previous.get("mode")
                ):
                    raise ValueError("请在插件设置页确认凭证与请求路径")
                if old and any(
                    entry.get(k) != old.get(k)
                    for k in (
                        "allow_main_chat",
                        "allow_subtasks",
                        "timeout_sec",
                        "enabled",
                    )
                ):
                    raise ValueError("请在插件设置页修改执行器策略")
                entries[entry["id"]] = entry
            elif name == "custom_provider_delete":
                entries.pop(args["id"])
            else:
                raise ValueError("未知工具")
            await self._save(list(entries.values()))
        return {"ok": True}

    def get_status_panel(self):
        return {
            "phase": "ready",
            "summary": f"已接入 {len(self.entries)} 个模型服务",
            "checklist": [
                {
                    "id": r["id"],
                    "label": r["id"],
                    "status": "ok" if r["status"] == "ready" else "pending",
                    "detail": (
                        f"{PROTOCOL_LABELS.get(r['protocol'], '未知接口')} · "
                        f"{STATUS_LABELS.get(r['status'], '状态未知')} · {len(r['models'])} 个模型"
                    ),
                }
                for r in self.rows()
            ],
        }

    async def render_view(self, view_id, params, ctx):
        rows = self.rows()
        return ViewPayload(
            view_id,
            "已接入的模型服务",
            spec={
                "blocks": [
                    {
                        "type": "kpi_grid",
                        "items": [{"label": "服务数量", "value": str(len(rows))}],
                    },
                    {
                        "type": "data_table",
                        "columns": ["服务简称", "接口类型", "状态", "模型数", "服务域名"],
                        "rows": [
                            [
                                r["id"],
                                PROTOCOL_LABELS.get(r["protocol"], "未知接口"),
                                STATUS_LABELS.get(r["status"], "状态未知"),
                                str(len(r["models"])),
                                r["host"],
                            ]
                            for r in rows
                        ],
                    },
                ]
            },
        )
