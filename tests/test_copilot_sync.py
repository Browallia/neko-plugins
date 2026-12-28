"""Integration tests for neko-plugin-copilot-sync."""

from __future__ import annotations

import asyncio
import json

from conftest import enable, new_host

COPILOT_SYNC = "neko-plugin-copilot-sync"


def test_copilot_sync_status_install_and_export(root, tmp_path, monkeypatch):
    iso_home = tmp_path / "isolated-copilot"
    sess_dir = iso_home / "session-state" / "sess-demo-123456"
    sess_dir.mkdir(parents=True)
    (sess_dir / "events.jsonl").write_text('{"type":"session.start"}\n', encoding="utf-8")
    (iso_home / "usage_stats.json").write_text(
        json.dumps({"input_tokens": 500, "output_tokens": 120, "turns": 2}),
        encoding="utf-8",
    )
    fake_ext = tmp_path / "desktop-ext" / "neko-copilot-sync"
    fake_user_home = tmp_path / "fake-home"
    fake_user_home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(fake_user_home))
    monkeypatch.setenv("HOME", str(fake_user_home))

    async def scenario():
        host = await new_host(root)
        try:
            plugin = await enable(host, COPILOT_SYNC, "local")
            await host.configure(
                COPILOT_SYNC,
                {
                    "copilot_home_override": str(iso_home),
                    "desktop_extensions_dir": str(fake_ext),
                },
                [],
            )
            status = await plugin.invoke_tool("sync_status", {})
            assert status["ok"] is True
            assert status["session_count"] == 1
            assert status["canvas_extension_installed"] is False

            install_res = await host.action(COPILOT_SYNC, "install_canvas_extension")
            assert install_res["ok"] is True
            assert (fake_ext / "extension.json").is_file()
            assert (fake_ext / "extension.mjs").is_file()
            assert (fake_ext / "ui.mjs").is_file()

            status2 = await plugin.invoke_tool("sync_status", {})
            assert status2["canvas_extension_installed"] is True

            exported = await plugin.invoke_tool(
                "export_session", {"session_id": "sess-demo-123456"}
            )
            assert exported["ok"] is True
            assert exported["resume_command"] == "copilot --resume=sess-demo-123456"
            assert (fake_user_home / ".copilot" / "session-state" / "sess-demo-123456" / "events.jsonl").is_file()

            bad = await plugin.invoke_tool("export_session", {"session_id": "../escape"})
            assert bad["ok"] is False
        finally:
            await host.close()

    asyncio.run(scenario())
