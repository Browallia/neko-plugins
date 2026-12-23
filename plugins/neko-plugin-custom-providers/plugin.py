"""Configurable standard HTTP providers and host-managed Codex profiles."""

import asyncio
import json
import time
from functools import partial
from urllib.parse import urlsplit

import httpx

from backend.plugins.sdk import (
    ActionResult,
    FunctionRuntimeAdapter,
    PluginBase,
    ProviderCapabilities,
    ProviderDescriptor,
    ProviderHealth,
    ViewPayload,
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
            models = await discovery.discover(self.entry, self.ctx.secret_vault)
            if self.models and not models:
                raise ValueError("empty model refresh")
        except Exception:
            self.status = "degraded"
            raise
        if models != self.models and self.entry["protocol"] == "codex-cli-profile":
            # Same isolated home: the next app-server process reads the refreshed catalog.
            self.adapter = self.ctx.codex_profiles.create_adapter(
                codex_profile.profile(self.entry, models)
            )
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
                    async with httpx.AsyncClient(
                        timeout=4, trust_env=False, follow_redirects=False
                    ) as client:
                        response = await client.head(
                            self.entry["base_url"]
                            + MODULES[self.entry["protocol"]].PATH,
                            headers=hdr,
                        )
                        # Generation routes often accept only POST. A 405 still establishes reachability.
                        if response.status_code not in (400, 404, 405, 501):
                            response.raise_for_status()
                health = ProviderHealth(
                    bool(self.models), "ready" if self.models else "unconfigured"
                )
            except httpx.HTTPError:
                health = ProviderHealth(False, "unavailable", "上游连通性检测失败")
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
                )
                self.adapter = FunctionRuntimeAdapter(
                    self.entry["id"], run, self.health_check
                )
        return self.adapter

    async def aclose(self):
        # Per-turn clients and host-owned processes are closed by their active turn, not by unregistering.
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
                    raise ValueError("请先填写导入草稿或快速添加字段")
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
                    raise ValueError("凭证名称与草稿不匹配")
                await self.ctx.secret_vault.set(name, value)
            await self._save(entries)
        return ActionResult(True, "已导入配置")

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

    async def health_check_all(self):
        for p in self.instances.values():
            p.probe_requested = True
        return await self.refresh_all_models()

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
            self.instances[pid].probe_requested = True
            health = await self.ctx.refresh_runtime_provider(pid)
            return {"ok": health.available, "status": health.status}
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
            "summary": f"{len(self.entries)} 个自定义执行器",
            "checklist": [
                {
                    "id": r["id"],
                    "label": r["id"],
                    "status": "ok" if r["status"] == "ready" else "pending",
                    "detail": f"{r['protocol']} · {r['status']} · {len(r['models'])} models",
                }
                for r in self.rows()
            ],
        }

    async def render_view(self, view_id, params, ctx):
        rows = self.rows()
        return ViewPayload(
            view_id,
            "自定义执行器",
            spec={
                "blocks": [
                    {
                        "type": "kpi_grid",
                        "items": [{"label": "执行器数量", "value": str(len(rows))}],
                    },
                    {
                        "type": "data_table",
                        "columns": ["ID", "协议", "状态", "模型数", "主机"],
                        "rows": [
                            [
                                r["id"],
                                r["protocol"],
                                r["status"],
                                str(len(r["models"])),
                                r["host"],
                            ]
                            for r in rows
                        ],
                    },
                ]
            },
        )
