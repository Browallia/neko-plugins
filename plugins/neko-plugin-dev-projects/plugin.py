import asyncio
import json
import os
import plistlib
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from backend.core import config
from backend.plugins.sdk import ActionResult, BriefingSection, PluginBase
from backend.runtime import codex_catalog

from .projects import api, codex_sync, host, models, runtime, store


def desktop_version(app):
    try:
        with (Path(app).expanduser() / "Contents/Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
        return info.get("CFBundleShortVersionString") or info.get("CFBundleVersion")
    except (
        OSError,
        ValueError,
        AttributeError,
        RuntimeError,
        plistlib.InvalidFileException,
    ):
        return None


def loopback_bridge_url(url):
    # Match the whole authority, not a hostname suffix. Reject credentials,
    # alternate IP spellings and ambiguous separators before handing off to HTTPX.
    if not isinstance(url, str) or re.search(r"[\s\\?#\x00-\x1f\x7f]", url):
        raise ValueError("Copilot 桥必须使用本机回环 HTTP(S) 地址")
    parts = urlsplit(url)
    if (
        parts.scheme not in {"http", "https"}
        or not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?", parts.netloc, re.ASCII | re.I)
        or parts.port == 0
    ):
        raise ValueError("Copilot 桥必须使用本机回环 HTTP(S) 地址")
    return url.rstrip("/")


def register(path, provider):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(json.dumps({**provider, "host_pid": os.getpid()}).encode())
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def default_catalog():
    path = Path("~/.codex-copilot/models.json").expanduser()
    return str(path)


class Companion(PluginBase):
    version = None
    bridge = "未检测"
    registered = None

    @property
    def path(self):
        return config.ROOT / "runtime/codex_provider.json"

    session = None

    def validate_config(self, config):
        loopback_bridge_url(config["copilot_base_url"])

    def get_api_router(self):
        return api.router

    async def on_load(self):
        await asyncio.to_thread(host.initialize, self.ctx)
        session = runtime.lifespan()
        await session.__aenter__()
        self.session = session
        await asyncio.to_thread(self.refresh_inbox)
        await self.on_config_changed({}, self.ctx.config)

    def refresh_inbox(self):
        items = store.projects(include_archived=True)
        store.update_badge(items)
        for project in items:
            store.project_attention(project)

    async def on_config_changed(self, old, new):
        if new.get("codex_desktop_sync"):
            await self.probe_desktop()
        await self.sync_copilot_bridge()

    def unregister(self):
        if self.registered and config.runtime_codex_provider() == self.registered:
            self.path.unlink(missing_ok=True)
        self.registered = None

    async def on_unload(self):
        self.unregister()
        if self.session:
            await self.session.__aexit__(None, None, None)
            self.session = None

    async def probe_desktop(self):
        app = self.ctx.config.get("app_path") or "/Applications/ChatGPT.app"
        self.version = await asyncio.to_thread(desktop_version, app)
        if not self.version:
            return ActionResult(False, error="未检测到 ChatGPT.app 版本")
        return ActionResult(True, f"ChatGPT {self.version}")

    async def sync_copilot_bridge(self):
        cfg = self.ctx.config
        if not cfg["copilot_bridge_enabled"]:
            self.unregister()
            self.bridge = "已关闭"
            return ActionResult(False, error=self.bridge)
        try:
            provider = config.validate_codex_provider(
                {
                    "name": "codex-copilot",
                    "base_url": loopback_bridge_url(cfg["copilot_base_url"]),
                    "model_catalog_json": cfg.get("copilot_model_catalog_json")
                    or default_catalog(),
                    "http_headers": {"X-Codex-Copilot-Surface": "codex"},
                }
            )
            if not provider:
                raise ValueError
            models = await asyncio.to_thread(codex_catalog.provider_models, provider)
            if not models:
                self.unregister()
                self.bridge = "模型目录不可用或没有可见模型"
                return ActionResult(False, error=self.bridge)
            async with httpx.AsyncClient(timeout=2, trust_env=False, follow_redirects=False) as client:
                response = await client.get(provider["base_url"] + "/health")
                health = response.raise_for_status().json()
            if (
                not isinstance(health, dict)
                or health.get("bridge") != "codex-copilot"
                or health.get("status") != "ok"
            ):
                self.unregister()
                self.bridge = "桥身份不匹配或未登录"
                return ActionResult(False, error=self.bridge)
            register(self.path, provider)
            self.registered = provider
        except (ValueError, OSError, httpx.HTTPError):
            self.unregister()
            self.bridge = "请检查桥地址、服务和注册文件权限"
            return ActionResult(False, error=self.bridge)
        self.bridge = f"已连接，{len(models)} 个可见模型"
        if config.codex_provider() != provider:
            self.bridge += "，当前由 config.toml 控制路由"
        return ActionResult(True, self.bridge)

    async def sync_codex_squads(self):
        ids = await asyncio.to_thread(codex_sync.sync_squads)
        return ActionResult(True, f"已同步 {len(ids)} 个项目", data={"synced_ids": ids})

    def get_status_panel(self):
        return {
            "summary": f"ChatGPT {self.version or '未检测到'} · Copilot {self.bridge}"
        }

    async def invoke_tool(self, name, args):
        try:
            return await asyncio.to_thread(self.command, name, args.copy())
        except HTTPException as exc:
            return dict(
                ok=False,
                error=exc.detail,
                status=exc.status_code,
                skipped="invalid_request",
            )
        except (TypeError, ValueError, KeyError):
            return dict(ok=False, error="参数无效", skipped="invalid_request")

    def command(self, name, args):
        if name == "list_projects":
            return dict(
                ok=True, items=[store.summary(p) for p in store.projects(**args)]
            )
        pid = args.pop("project_id")
        if name == "inspect_project":
            return dict(ok=True, **store.detail(store.read(pid)))
        if name == "watch_project":
            return dict(ok=True, summary=store.watch(pid, models.Watch(**args)))
        if name == "resolve_project_gate":
            revision = args.pop("expected_revision")
            resolution = models.Resolution(id=args.pop("gate_id"), **args)
            return dict(
                ok=True,
                **store.update(
                    pid,
                    models.Update(expected_revision=revision, resolve_gate=resolution),
                ),
            )
        raise ValueError

    async def resolve_attention_decision(
        self, item_key, *, option_id, resolution_text, mode, expected_revision
    ):
        if not item_key.startswith("gate:"):
            raise HTTPException(409, "待办已失效")
        pid = item_key.removeprefix("gate:")
        project = await asyncio.to_thread(store.read, pid)
        store.check_revision(project, expected_revision)
        gate = project["state"]["active_gate"]
        if not gate or gate["status"] != "open":
            raise HTTPException(409, "待决事项已处理")
        changes = mode != "option"
        if changes:
            option_id = None
        elif not isinstance(option_id, str) or not option_id:
            raise HTTPException(409, "选项已失效")
        elif gate["options"]:
            choice = store.gate_options(gate).get(option_id)
            if not choice:
                raise HTTPException(409, "选项已失效")
            option_id = choice["id"]
        elif option_id in ("approve", "changes"):
            changes = option_id == "changes"
            option_id = None
        else:
            raise HTTPException(409, "选项已失效")
        resolution = models.Resolution(
            id=gate["id"],
            status="changes_requested" if changes else "approved",
            option_id=option_id,
            resolution_text=resolution_text or ("已关闭" if changes else ""),
        )
        return await asyncio.to_thread(
            store.update,
            pid,
            models.Update(expected_revision=expected_revision, resolve_gate=resolution),
        )

    async def build_briefing_section(self, request):
        items = [store.summary(p) for p in await asyncio.to_thread(store.projects)]
        pending = [s for s in items if store.needs_notification(s)]
        return BriefingSection(
            section_id="projects",
            title="研发项目",
            status="ok" if items else "empty",
            summary=f"{len(items)} 个项目，{len(pending)} 个需要处理",
            highlights=[f"{s['title']} · {s['attention_summary']}" for s in pending],
        )
