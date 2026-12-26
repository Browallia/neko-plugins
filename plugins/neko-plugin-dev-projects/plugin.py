import asyncio
import contextvars
import plistlib
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException

from neko_plugin_sdk import (
    ActionResult,
    DigestFact,
    DigestItem,
    DigestRequest,
    PluginBase,
    PluginHttpError,
)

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
    # alternate IP spellings and ambiguous separators before handing off to the managed HTTP port.
    if not isinstance(url, str) or re.search(r"[\s\\?#\x00-\x1f\x7f]", url):
        raise ValueError("Copilot 连接地址必须指向这台电脑（例如 localhost）")
    parts = urlsplit(url)
    if (
        parts.scheme not in {"http", "https"}
        or not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?", parts.netloc, re.ASCII | re.I)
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
    session = None

    def validate_config(self, config):
        loopback_bridge_url(config["copilot_base_url"])

    def get_api_router(self):
        return api.router

    async def on_load(self):
        host.loop = asyncio.get_running_loop()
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
        else:
            self.version = None
        self.bridge = "待检测" if new.get("copilot_bridge_enabled") else "未开启诊断"

    async def on_unload(self):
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
            self.bridge = "未开启诊断"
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
            models = await asyncio.to_thread(self.ctx.runtime.codex_provider_models, provider)
            if not models:
                self.bridge = "模型目录不可用或没有可见模型"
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
                self.bridge = "桥身份不匹配或未登录"
                return ActionResult(False, error=self.bridge)
        except (ValueError, OSError, PluginHttpError):
            self.bridge = "请检查桥地址、服务和模型目录"
            return ActionResult(False, error=self.bridge)
        self.bridge = f"已连接，{len(models)} 个可见模型"
        self.bridge += "（仅诊断；模型路由由宿主管理）"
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

    async def collect_digest(self, request: DigestRequest) -> DigestItem | None:
        if request.scope not in ("daily", "weekly", "dreaming"):
            return None
        if request.max_items < 1 or (
            request.scope == "dreaming"
            and (not request.include_facts or request.max_fact_chars <= 0)
        ):
            return None
        return await asyncio.to_thread(project_digest, request)

    async def on_forge_watches_updated(self, event, data):
        pid = str(data.get("project_id") or "").strip().removeprefix("project:")
        watches = data.get("watches")
        if pid and isinstance(watches, list):
            api.set_external_watches(pid, [w for w in watches if isinstance(w, dict)])

    async def on_forge_batch(self, event, data):
        target_id = str(data.get("target_id") or "").strip()
        message = str(data.get("message") or "").strip()
        event_keys = [
            str(k) for k in (data.get("event_keys") or []) if isinstance(k, str) and k
        ]
        if not target_id or not message or not event_keys:
            return
        raw_attempt = data.get("attempt")
        attempt = raw_attempt if isinstance(raw_attempt, int) and raw_attempt > 1 else 1
        base_seed = f"forge:{target_id}:" + ",".join(sorted(event_keys))
        base_request_id = str(uuid5(NAMESPACE_URL, base_seed))
        request_id = str(
            uuid5(NAMESPACE_URL, base_seed + (f":a{attempt}" if attempt > 1 else ""))
        )
        if target_id.startswith("thread:"):
            thread_id = target_id.removeprefix("thread:")
            if thread_id:
                await runtime.start_thread_batch(thread_id, request_id, event_keys, message)
            return
        pid = target_id.removeprefix("project:")
        if not pid or ":" in pid:
            return
        if attempt > 1:
            try:
                prior_status = await asyncio.to_thread(
                    runtime.batch_message_status, pid, base_request_id
                )
            except HTTPException as exc:
                if exc.status_code == 404:
                    self.ctx.emit_domain_event(
                        "dev_projects.delivery_settled",
                        {
                            "target_id": target_id,
                            "request_id": request_id,
                            "event_keys": event_keys,
                            "status": "archived",
                        },
                    )
                return
            except sqlite3.Error:
                return
            if prior_status == "archived":
                self.ctx.emit_domain_event(
                    "dev_projects.delivery_settled",
                    {
                        "target_id": target_id,
                        "request_id": request_id,
                        "event_keys": event_keys,
                        "status": "archived",
                    },
                )
                return
            if prior_status == "done":
                self.ctx.emit_domain_event(
                    "dev_projects.delivery_settled",
                    {
                        "target_id": target_id,
                        "request_id": request_id,
                        "event_keys": event_keys,
                        "status": "done",
                    },
                )
                return
            if prior_status in ("queued", "running"):
                return
        # An existing worker may claim the message as soon as enqueue commits.
        if not runtime.register_external_batch(pid, request_id, event_keys, target_id):
            return
        try:
            body = models.Send(text=message, request_id=request_id, mode="queue")
            result = await asyncio.to_thread(runtime.enqueue_message, pid, "", body)
        except HTTPException as exc:
            archived = exc.status_code == 404 or (
                exc.status_code == 409 and "恢复项目" in str(exc.detail)
            )
            runtime.settle_project_batch(pid, request_id, "archived" if archived else "failed")
            return
        except (sqlite3.Error, ValueError):
            runtime.settle_project_batch(pid, request_id, "failed")
            return
        if result.get("deduplicated"):
            # A retry after a lost acknowledgement must not replay a finished turn.
            status = result["message"]["status"]
            if status in ("done", "failed"):
                runtime.settle_project_batch(pid, request_id, status)
        else:
            # Start the project anchor turn in a fresh context so its async terminal
            # delivery_settled / watch_requested events are independent root events.
            loop = asyncio.get_running_loop()
            loop.call_soon(
                runtime.start,
                pid,
                "",
                self.ctx.runtime.run_turn,
                False,
                context=contextvars.Context(),
            )


def project_digest(request: DigestRequest) -> DigestItem | None:
    # This store has a live snapshot, not historical project state. Read it
    # without refreshing Git, publishing attention, or starting any runtimes.
    items = [store.summary(project) for project in store.projects()]
    gates = [item for item in items if item["lifecycle"] == "needs_you"]
    blocked = [item for item in items if item["lifecycle"] == "exception"]
    running = sum(item["lifecycle"] == "active" for item in items)
    open_criteria = sum(
        item["criteria_progress"]["total"] - item["criteria_progress"]["verified"]
        for item in items
    )
    running_slots = sum(
        slot["activity"] == "running" for item in items for slot in item["slot_pulse"]
    )
    as_of = datetime.now(UTC).isoformat(timespec="seconds")
    focus = gates or blocked
    deep_link = f"#projects/{focus[0]['id']}" if len(focus) == 1 else "#projects"
    facts = []
    if request.include_facts and items:
        remaining = min(320, request.max_fact_chars)
        # Counts only: no repository names, paths, Gate prose or runtime transcripts.
        for fact_id, text, kind, tone in (
            (
                "blocking-gates",
                f"{len(gates)} 个项目有待拍板门禁，另有 {len(blocked)} 个项目有执行异常。",
                "blocker" if focus else "metric",
                "warn" if focus else "neutral",
            ),
            (
                "active-projects",
                f"项目工作台有 {len(items)} 个未归档项目，其中 {running} 个处于推进状态。",
                "metric",
                "neutral",
            ),
            (
                "sprint-load",
                f"小队进度：{running_slots} 位成员正在工作，{open_criteria} 项待验收。",
                "metric",
                "neutral",
            ),
        ):
            if len(text) <= min(120, remaining):
                facts.append(
                    DigestFact(
                        fact_id,
                        "dev",
                        text,
                        kind=kind,
                        tone=tone,
                        sensitivity="normal",
                        as_of=as_of,
                        deep_link="#projects",
                    )
                )
                remaining -= len(text)
    if request.scope == "dreaming":
        return (
            DigestItem(
                section_id="projects_dreaming", title="研发项目事实", facts=facts
            )
            if facts
            else None
        )
    return DigestItem(
        section_id="projects",
        title="研发项目",
        subtitle="当前工作台快照",
        status="ok" if items else "empty",
        summary=f"{len(items)} 个未归档项目，{len(gates)} 个待拍板，{len(blocked)} 个有执行异常。",
        metrics=[
            {"label": "推进中", "value": running},
            {
                "label": "待拍板",
                "value": len(gates),
                "tone": "warn" if gates else "neutral",
            },
            {"label": "未验证验收项", "value": open_criteria},
        ]
        if items
        else [],
        highlights=[
            f"{item['title']} · {item['attention_summary']}"[:160]
            for item in (gates + blocked)[:3]
        ],
        data_as_of=as_of,
        deep_link=deep_link,
        ask_prompt="帮我梳理项目工作台当前的推进进度、待拍板门禁和验收负载。"
        if items
        else "",
        dedup_keys=("*",),
        facts=facts,
    )
