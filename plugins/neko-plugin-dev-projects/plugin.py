import asyncio
import plistlib
import re
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException

from neko_plugin_sdk import (
    ActionResult,
    DigestFact,
    DigestItem,
    DigestRequest,
    PluginBase,
    PluginHttpError,
    ViewRenderContext,
)

from .projects import api, cards, codex_match, forge, host, models, runtime, store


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
    # alternate IP spellings and ambiguous separators before handing off to the managed HTTP port.
    if not isinstance(url, str) or re.search(r"[\s\\?#\x00-\x1f\x7f]", url):
        raise ValueError("Copilot 连接地址必须指向这台电脑（例如 localhost）")
    parts = urlsplit(url)
    if (
        parts.scheme not in {"http", "https"}
        or not re.fullmatch(
            r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?",
            parts.netloc,
            re.ASCII | re.I,
        )
        or parts.port == 0
    ):
        raise ValueError("Copilot 连接地址必须指向这台电脑（例如 localhost）")
    return url.rstrip("/")


def default_catalog():
    path = Path("~/.codex-copilot/models.json").expanduser()
    return str(path)


class Companion(PluginBase):
    version = None
    bridge = "未检测"
    initialized = False

    def validate_config(self, config):
        loopback_bridge_url(config["copilot_base_url"])

    def get_api_router(self):
        return api.router

    async def on_load(self):
        runtime.require_project_runtime(self.ctx.runtime)
        await asyncio.to_thread(host.initialize, self.ctx)
        self.initialized = True
        await self.on_config_changed({}, self.ctx.config)
        await runtime.load()

    async def on_config_changed(self, old, new):
        if new.get("codex_desktop_sync"):
            await self.probe_desktop()
        else:
            self.version = None
        self.bridge = "待检测" if new.get("copilot_bridge_enabled") else "未开启连接检查"

    async def on_unload(self):
        if self.initialized:
            await runtime.close()
            self.initialized = False

    async def probe_desktop(self):
        app = self.ctx.config.get("app_path") or "/Applications/ChatGPT.app"
        self.version = await asyncio.to_thread(desktop_version, app)
        if not self.version:
            return ActionResult(False, error="无法读取版本，请检查 ChatGPT 应用位置。")
        return ActionResult(True, f"ChatGPT {self.version}")

    async def sync_copilot_bridge(self):
        cfg = self.ctx.config
        if not cfg["copilot_bridge_enabled"]:
            self.bridge = "未开启连接检查"
            return ActionResult(False, error=self.bridge)
        try:
            provider = self.ctx.runtime.validate_codex_provider(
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
            models = await asyncio.to_thread(
                self.ctx.runtime.codex_provider_models, provider
            )
            if not models:
                self.bridge = "没有读到可用模型，请检查模型列表文件的位置和内容。"
                return ActionResult(False, error=self.bridge)
            response = await self.ctx.http.get(
                provider["base_url"] + "/health",
                timeout=2,
                max_response_bytes=65536,
                allow_loopback=True,
            )
            health = response.raise_for_status().json()
            if (
                not isinstance(health, dict)
                or health.get("bridge") != "codex-copilot"
                or health.get("status") != "ok"
            ):
                self.bridge = "未能连接到可用的 Copilot 服务。请检查服务地址，启动本机服务并登录 Copilot。"
                return ActionResult(False, error=self.bridge)
        except (ValueError, OSError, PluginHttpError):
            self.bridge = "检查未完成。请确认本机 Copilot 服务已启动，地址和模型列表文件填写正确。"
            return ActionResult(False, error=self.bridge)
        self.bridge = f"已连接。模型列表中有 {len(models)} 个模型。本次检查没有更改 Neko 使用的模型。"
        return ActionResult(True, self.bridge)

    def get_status_panel(self):
        lines = ["在主会话说出目标，或前往「项目」创建项目。无需配置桌面应用或 Copilot。"]
        if self.version or self.ctx.config.get("codex_desktop_sync"):
            lines.append(f"ChatGPT {self.version}" if self.version else "未读到 ChatGPT 版本，请检查应用位置。")
        if self.ctx.config.get("copilot_bridge_enabled"):
            lines.append(f"Copilot {self.bridge}")
        return {"summary": " ".join(lines)}

    async def invoke_tool(self, name, args):
        try:
            result = await api.command(name, args.copy())
            if name in ("create_project", "control_project"):
                result = dict(store.summary(result), _ui_view=cards.progress(result))
            elif name == "update_project":
                result = store.summary(result)
            elif name == "inspect_project" and not {"workdir", "codex_session_id", "section"}.intersection(args):
                result["_ui_view"] = cards.progress(result)
            elif name == "send_project_message":
                project = await asyncio.to_thread(api.detail, args["project_id"])
                result["_ui_view"] = cards.progress(project)
            return {"ok": True, **result}
        except PermissionError:
            return dict(
                ok=False, error="无权访问该项目", status=403, skipped="invalid_request"
            )
        except HTTPException as exc:
            return dict(
                ok=False,
                error=exc.detail,
                status=exc.status_code,
                skipped="invalid_request",
            )
        except (TypeError, ValueError, KeyError):
            return dict(ok=False, error="参数无效", skipped="invalid_request")

    async def render_view(self, view_id, params, ctx: ViewRenderContext):
        if (
            view_id != cards.VIEW_ID
            or not isinstance(params, Mapping)
            or set(params) != {"project_id"}
        ):
            return None
        pid = params["project_id"]
        if not isinstance(pid, str) or not re.fullmatch(r"proj-[0-9a-f]{32}", pid):
            return None
        api.authorize(self.ctx.runtime.caller_owner(), "inspect_project", pid)
        return cards.progress(await asyncio.to_thread(api.detail, pid))

    async def on_task_delivery(self, project_id, payload):
        return await runtime.delivery(project_id, payload)

    async def on_forge_watches_updated(self, event, data):
        pid = str(data.get("project_id") or "").strip().removeprefix("project:")
        if pid and type(data.get("reset_revision")) is int:
            await asyncio.to_thread(forge.confirm_reset, pid, data["reset_revision"])
            return
        if pid and isinstance(data.get("watches"), list):
            await asyncio.to_thread(forge.set_watches, pid, data["watches"], data.get("removed"), data)
            if data.get("removed") and getattr(self.ctx.runtime, "supports_followup_confirmation", False):
                for ref in data.get("revocations", []):
                    await asyncio.to_thread(self.ctx.runtime.revoke_followup, pid, ref)
            api.confirm_watch(pid, data)
            self.ctx.publish_event("project_watches", {"project_id": pid})

    async def on_match_requested(self, event, data):
        lookup = codex_match.goal_matches if data.get("projects_only") else codex_match.suggest
        matches = await asyncio.to_thread(lookup, data["refs"])
        self.ctx.emit_domain_event("dev_projects.match_resolved",
                                   dict(request_id=data["request_id"], matches=matches))

    async def on_intake_requested(self, event, data):
        try:
            if data.get("action") == "sync_followups":
                completed = await asyncio.to_thread(forge.sync_followups, data["items"])
                self.ctx.emit_domain_event("dev_projects.intake_resolved",
                                           dict(request_id=data["request_id"], completed=completed))
                return
            target = await asyncio.to_thread(forge.intake, data)
        except (HTTPException, ValueError, OSError, sqlite3.Error, KeyError):
            target = ""
        self.ctx.emit_domain_event("dev_projects.intake_resolved",
                                   dict(request_id=data["request_id"], target_id=target))

    async def on_forge_batch(self, event, data):
        await forge.batch(data, runtime.send)

    async def resolve_attention_decision(
        self, item_key, *, option_id, resolution_text, mode, expected_revision
    ):
        if not item_key.startswith("project:"):
            raise HTTPException(409, "待确认事项已失效")
        if mode == "option" and option_id in ("pause", "continue"):
            pause = option_id == "pause"
            decision = "暂停项目" if pause else "继续推进"
        elif mode == "custom" and resolution_text.strip():
            pause, decision = False, resolution_text.strip()
        else:
            raise HTTPException(409, "请明确选择或填写决定")
        return await runtime.update(
            item_key.removeprefix("project:"),
            models.Update(
                expected_revision=expected_revision,
                action="pause" if pause else None,
                blocker="",
            ),
            decision=decision,
        )

    async def collect_digest(self, request: DigestRequest) -> DigestItem | None:
        if (
            request.scope not in ("daily", "weekly", "dreaming")
            or request.max_items < 1
        ):
            return None
        items = await asyncio.to_thread(store.projects, False)
        waiting = [p for p in items if p["blocker"] and p["status"] != "paused"]
        failed = [p for p in items if p["status"] == "failed"]
        running = sum(p["status"] == "running" for p in items)
        remaining = sum(not c["verified"] for p in items for c in p["criteria"])
        stamp = store.now()
        facts = []
        budget = request.max_fact_chars if request.include_facts and items else 0
        # Offline facts are counts only; never include repository or conversation text.
        for key, text in (
            (
                "waiting",
                f"{len(waiting)} 个项目等待确认，{len(failed)} 个项目执行失败。",
            ),
            (
                "active-projects",
                f"{len(items)} 个未归档项目，其中 {running} 个正在推进。",
            ),
            ("criteria", f"{remaining} 项待验收。"),
        ):
            if len(text) <= budget:
                facts.append(
                    DigestFact(key, "dev", text, as_of=stamp, deep_link="#projects")
                )
                budget -= len(text)
        if request.scope == "dreaming":
            return (
                DigestItem("projects_dreaming", "项目概况", facts=facts)
                if facts
                else None
            )
        link = "#projects/" + waiting[0]["id"] if len(waiting) == 1 else "#projects"
        return DigestItem(
            "projects",
            "研发项目",
            status="ok" if items else "empty",
            summary=f"{len(items)} 个未归档项目，{len(waiting)} 个等待确认，{len(failed)} 个执行失败。",
            metrics=[
                {"label": "推进中", "value": running},
                {"label": "等待确认", "value": len(waiting)},
                {"label": "待验收", "value": remaining},
            ]
            if items
            else [],
            highlights=[f"{p['title']} · {p['blocker']}"[:160] for p in waiting[:3]],
            data_as_of=stamp,
            deep_link=link,
            ask_prompt="梳理项目进展和需要我决定的事项。",
            dedup_keys=("*",),
            facts=facts,
        )
