"""Configurable standard HTTP providers and host-managed Codex profiles."""

import asyncio
import json
import time
from dataclasses import dataclass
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
    RuntimeEvent,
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


@dataclass(frozen=True)
class RoutingCapabilities(ProviderCapabilities):
    # Additive extension for SDK 1.5 hosts without the auxiliary field yet.
    supports_auxiliary: bool = False


class ForegroundRunner:
    """Fail closed for SDK 1.5 hosts that do not filter aux_llm candidates."""

    def __init__(self, runner):
        self.runner = runner

    def __getattr__(self, name):
        return getattr(self.runner, name)

    def stream(self, turn, cancel_event=None):
        # Read-only project turns can also set auxiliary, but are streamed.
        if turn.auxiliary and not turn.stream_response:
            return self.declined()
        return self.runner.stream(turn, cancel_event)

    @staticmethod
    async def declined():
        # Report a policy skip rather than a provider outage to the registry.
        yield RuntimeEvent("meta", {"exit_code": 1, "skipped": "auxiliary_disabled"})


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
        self.failures = 0
        self.retry_at = 0.0
        self.generation = 0
        self.checked = 0
        self.last_health = None
        self.status = "unconfigured"
        self.adapter = None

    def route(self, runner):
        return runner if self.entry.get("supports_auxiliary", False) else ForegroundRunner(runner)

    def descriptor(self):
        e = self.entry
        native = e["protocol"] == "codex-cli-profile"
        opts = e["protocol_options"]
        caps = RoutingCapabilities(
            supports_auxiliary=e.get("supports_auxiliary", False),
            execution_kind="codex_profile" if native else "api",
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

    def record_failure(self):
        self.failures += 1
        if self.failures >= 2:
            self.retry_at = time.monotonic() + min(600, 300 * (self.failures - 1))
            self.status = "unavailable"
            self.probe_requested = False

    async def list_models(self):
        if time.monotonic() < self.retry_at:
            return self.models
        self.generation += 1
        generation = self.generation
        try:
            models = await discovery.discover(self.entry, self.ctx.secret_vault, self.ctx.http)
            if generation != self.generation:
                return self.models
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
                adapter = self.ctx.codex_profiles.create_adapter(
                    codex_profile.profile(self.entry, models)
                )
                self.adapter = self.route(adapter)
        except Exception:
            if generation == self.generation:
                self.status = "degraded"
                self.record_failure()
                if self.retry_at > time.monotonic():
                    return self.models
            raise
        self.models = models
        self.checked = time.time()
        return models

    async def health_check(self):
        if time.monotonic() < self.retry_at:
            self.probe_requested = False
            return ProviderHealth(False, "unavailable", "连续探测失败，稍后自动重试")
        generation = self.generation
        try:
            timeout = 10 if self.entry["protocol"] == "codex-cli-profile" else 4
            async with asyncio.timeout(timeout):
                health = await self._probe()
        except Exception:
            # The registry retries a transient cold probe once, within its own budget.
            if self.last_health is None and not self.failures:
                if generation == self.generation:
                    self.record_failure()
                raise
            health = ProviderHealth(False, "unavailable", "健康检测失败")
        if generation == self.generation:
            self.last_health = health
            self.status = health.status
            if health.available:
                self.failures = 0
                self.retry_at = 0.0
            else:
                self.record_failure()
        return health

    async def _probe(self):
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
                    (self.probe_requested or self.failures)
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
                self.adapter = self.route(
                    FunctionRuntimeAdapter(self.entry["id"], run, self.health_check)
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
                    "supports_auxiliary": cfg.get("wizard_supports_auxiliary", False),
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
                affected = {
                    pid for pid, e in checked.items()
                    if name == e["auth"].get("secret_name")
                    or name in e.get("custom_header_secrets", {}).values()
                }
                if not affected:
                    raise ValueError("密钥备注名与模型配置中的密钥名称不一致")
                await self.ctx.secret_vault.set(name, value)
                for pid in affected:
                    self.instances.pop(pid, None)
            await self._save(entries)
        return ActionResult(True, "已应用模型配置")

    def validate_config(self, config):
        for entry in getattr(self, "entries", {}).values():
            validate(entry, config)
        if draft := config.get("quick_edit_json"):
            Store(self.ctx).check(json.loads(draft), config=config)

    async def _manual_refresh(self, ids, *, probe):
        async with self.lock:
            rebuild = False
            active = {}
            for pid in ids:
                provider = self.instances.get(pid)
                if provider is None:
                    continue
                if provider.retry_at:
                    # SDK 1.5 has no force flag. New identity also clears the
                    # registry's independent cooldown, even after local expiry.
                    provider.retry_at = 0.0
                    provider.failures = 0
                    provider = self.instances[pid] = Provider(self.ctx, provider.entry)
                    rebuild = True
                    provider.probe_requested = True
                elif probe:
                    provider.probe_requested = True
                active[pid] = provider
            if rebuild:
                # Registration already refreshes the entire batch once.
                await self.ctx.notify_providers_changed()
                return [
                    provider.last_health or ProviderHealth(False, "unavailable", "刷新失败")
                    for provider in active.values()
                ]
            return await asyncio.gather(
                *(self._refresh_one(pid, provider) for pid, provider in active.items())
            )

    async def _refresh_one(self, pid, provider):
        health = await self.ctx.refresh_runtime_provider(pid)
        if provider.entry["protocol"] == "codex-cli-profile" and provider.probe_requested:
            # The registry may have joined a refresh already probing the old adapter.
            health = await self.ctx.refresh_runtime_provider(pid)
        return health

    async def refresh_all_models(self):
        await self._manual_refresh(tuple(self.instances), probe=False)
        return ActionResult(True, "刷新完成")

    async def _probe_provider(self, pid):
        results = await self._manual_refresh((pid,), probe=True)
        return results[0] if results else None

    async def health_check_all(self):
        await self._manual_refresh(tuple(self.instances), probe=True)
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
            health = await self._probe_provider(args["id"])
            if health is None:
                return {"ok": False}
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
                if "supports_auxiliary" in patch:
                    raise ValueError("请在插件设置页修改后台路由权限")
                entry = old | patch
                discovery = entry.get("model_discovery")
                if not isinstance(discovery, dict):
                    raise ValueError("缺少模型发现配置")
                previous = old.get("model_discovery", {})
                # Check file binding before validation opens a local catalog.
                if discovery.get("catalog_file") != previous.get("catalog_file"):
                    raise ValueError("请在插件设置页确认本地文件绑定")
                entry = validate(entry, self.ctx.config)
                # Even credential-free providers may be trusted for private aux data.
                if old and any(
                    entry.get(k) != old.get(k)
                    for k in ("base_url", "protocol", "custom_headers", "model_discovery",
                              "auth", "custom_header_secrets")
                ):
                    raise ValueError("请在插件设置页确认凭证与请求路径")
                if not old and (entry["auth"]["type"] != "none" or entry.get("custom_header_secrets")):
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
