"""Lightweight companion plugin for zero-coupling Copilot Desktop Canvas sync."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from neko_plugin_sdk import ActionResult, PluginBase

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{6,127}$")
CANVAS_FILES = ("extension.json", "extension.mjs", "ui.mjs")


def _safe_path(raw: str, default: Path) -> Path:
    text = (raw or "").strip()
    if not text:
        return default.expanduser().resolve()
    candidate = Path(text).expanduser()
    if ".." in candidate.parts or "\x00" in text:
        raise ValueError("路径格式无效")
    return candidate.resolve()


class CopilotSyncPlugin(PluginBase):
    """Aggregates Neko isolated Copilot sessions, installs Canvas extension, and exports on demand."""

    def _isolated_copilot_home(self) -> Path:
        override = str(self.ctx.config.get("copilot_home_override") or "").strip()
        if override:
            return _safe_path(override, Path.home())
        if env_home := os.environ.get("PERSONAL_AGENT_COPILOT_HOME", "").strip():
            return Path(env_home).expanduser().resolve()
        if self.ctx.data_dir:
            agent_home = self.ctx.data_dir.parent.parent
            return (agent_home / "native" / "copilot").resolve()
        return (Path.home() / ".myagent" / "native" / "copilot").resolve()

    def _desktop_extension_dir(self) -> Path:
        override = str(self.ctx.config.get("desktop_extensions_dir") or "").strip()
        default = Path.home() / ".copilot" / "extensions" / "neko-copilot-sync"
        return _safe_path(override, default)

    def _snapshot_sync(self) -> dict[str, Any]:
        iso_home = self._isolated_copilot_home()
        sess_root = iso_home / "session-state"
        sessions: list[dict[str, Any]] = []
        if sess_root.is_dir() and not sess_root.is_symlink():
            for child in sorted(
                sess_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True
            ):
                if (
                    child.is_dir()
                    and not child.is_symlink()
                    and SESSION_ID_RE.fullmatch(child.name)
                ):
                    sessions.append(
                        {
                            "session_id": child.name,
                            "updated_at": int(child.stat().st_mtime),
                        }
                    )
        usage: dict[str, Any] = {}
        usage_file = iso_home / "usage_stats.json"
        if usage_file.is_file() and not usage_file.is_symlink():
            try:
                loaded = json.loads(usage_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    usage = loaded
            except (OSError, ValueError):
                pass
        ext_dir = self._desktop_extension_dir()
        ext_installed = all((ext_dir / name).is_file() for name in CANVAS_FILES)
        return {
            "isolated_home": str(iso_home),
            "session_count": len(sessions),
            "recent_sessions": sessions[:20],
            "usage": usage,
            "canvas_extension_dir": str(ext_dir),
            "canvas_extension_installed": ext_installed,
        }

    def _install_canvas_sync(self) -> dict[str, Any]:
        src_dir = Path(__file__).resolve().parent / "canvas_extension"
        dest_dir = self._desktop_extension_dir()
        if dest_dir.is_symlink():
            raise ValueError("目标扩展目录不能是符号链接")
        dest_dir.mkdir(parents=True, exist_ok=True)
        copied = []
        for name in CANVAS_FILES:
            src = src_dir / name
            if not src.is_file():
                raise ValueError(f"插件内缺少 Canvas 扩展文件：{name}")
            dst = dest_dir / name
            if dst.is_symlink():
                raise ValueError(f"目标文件不能是符号链接：{name}")
            dst.write_bytes(src.read_bytes())
            copied.append(name)
        return {"installed_dir": str(dest_dir), "files": copied}

    def _export_session_sync(self, session_id: str) -> dict[str, Any]:
        sid = (session_id or "").strip()
        if not SESSION_ID_RE.fullmatch(sid):
            raise ValueError("无效的 Copilot 会话 ID")
        iso_root = (self._isolated_copilot_home() / "session-state").resolve()
        src = (iso_root / sid).resolve()
        if not src.is_relative_to(iso_root) or not src.is_dir() or src.is_symlink():
            raise ValueError("隔离目录中找不到该 Copilot 会话")
        dest_root = (Path.home() / ".copilot" / "session-state").resolve()
        dest = (dest_root / sid).resolve()
        if not dest.is_relative_to(dest_root):
            raise ValueError("目标会话路径无效")
        if dest.exists():
            return {
                "ok": True,
                "session_id": sid,
                "already_exists": True,
                "resume_command": f"copilot --resume={sid}",
            }
        dest_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest, symlinks=False)
        return {
            "ok": True,
            "session_id": sid,
            "already_exists": False,
            "resume_command": f"copilot --resume={sid}",
        }

    def get_status_panel(self) -> dict[str, Any]:
        snap = self._snapshot_sync()
        installed = snap["canvas_extension_installed"]
        return {
            "phase": "running" if installed else "ready",
            "summary": (
                f"Canvas 同步扩展已安装 · 隔离目录共有 {snap['session_count']} 个 Copilot 会话"
                if installed
                else "尚未安装 Copilot Desktop 官方 Canvases 同步扩展，点击下方按钮一键安装。"
            ),
            "checklist": [
                {
                    "id": "canvas_ext",
                    "label": "Desktop Canvases 扩展",
                    "status": "ok" if installed else "warn",
                    "detail": "已安装到用户目录" if installed else "未安装",
                },
                {
                    "id": "isolated_sessions",
                    "label": "隔离会话目录",
                    "status": "ok",
                    "detail": f"共 {snap['session_count']} 个隔离会话，未混写桌面侧栏",
                },
            ],
        }

    async def invoke_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "sync_status":
            return {"ok": True, **(await asyncio.to_thread(self._snapshot_sync))}
        if tool_name == "export_session":
            try:
                return await asyncio.to_thread(
                    self._export_session_sync, str(args.get("session_id") or "")
                )
            except (ValueError, OSError) as exc:
                return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": f"未知工具：{tool_name}"}

    async def check_sync_status(self) -> ActionResult:
        snap = await asyncio.to_thread(self._snapshot_sync)
        return ActionResult(
            ok=True,
            message=f"已检测：隔离目录共 {snap['session_count']} 个会话，Canvas 扩展{'已安装' if snap['canvas_extension_installed'] else '未安装'}。",
            data=snap,
        )

    async def install_canvas_extension(self) -> ActionResult:
        try:
            res = await asyncio.to_thread(self._install_canvas_sync)
        except (ValueError, OSError) as exc:
            return ActionResult(ok=False, error=str(exc))
        self.ctx.notify_state_changed()
        return ActionResult(
            ok=True,
            message="已将 Neko 会话同步扩展安装到 Copilot Desktop 用户扩展目录，重载扩展后即可在侧栏 Canvases 打开。",
            data=res,
        )

    async def invoke_action(
        self, action_id: str, params: dict[str, Any] | None = None
    ) -> ActionResult:
        if action_id == "check_sync_status":
            return await self.check_sync_status()
        if action_id == "install_canvas_extension":
            return await self.install_canvas_extension()
        return ActionResult(ok=False, error=f"未知操作：{action_id}")
