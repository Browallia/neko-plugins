import asyncio
import hashlib
import importlib.util
import io
import json
import re
import struct
import tarfile

import httpx
import pytest
from conftest import (
    APPLE,
    BARK,
    CUSTOM_THEME,
    DEV_PROJECTS,
    REPO,
    TUNNEL,
    enable,
    mock_outbound,
    new_host,
)

from backend.core import storage
from backend.plugins import installer
from backend.plugins import manifest as plugin_manifest
from backend.plugins.manifest import HOST_VERSION, load_manifest, version_key
from neko_plugin_sdk import DeliveryResult, NotificationMessage

ANDROID_HEALTH = "neko-plugin-android-health"
CUSTOM_PROVIDERS = "neko-plugin-custom-providers"
FORGE_COLLAB = "neko-plugin-forge-collab"
WEBHOOK_NOTIFY = "neko-plugin-webhook-notify"
CONTRACT_VERSIONS = {
    ANDROID_HEALTH: ("2.0", "1.5.0"),
    APPLE: ("2.0", "1.5.0"),
    BARK: ("2.0", "1.5.0"),
    DEV_PROJECTS: ("2.0", "1.8.1"),
    TUNNEL: ("2.0", "1.6.0"),
    CUSTOM_PROVIDERS: ("2.0", "1.5.0"),
    CUSTOM_THEME: ("2.0", "1.5.0"),
    FORGE_COLLAB: ("2.0", "1.7.0"),
    WEBHOOK_NOTIFY: ("2.0", "1.5.0"),
}
PLUGIN_IDS = set(CONTRACT_VERSIONS)


@pytest.mark.parametrize("plugin_id", sorted(PLUGIN_IDS - {CUSTOM_THEME}))
def test_official_config_declares_chinese_labels(plugin_id):
    manifest = load_manifest(REPO / "plugins" / plugin_id)
    for name, field in manifest["config_schema"]["properties"].items():
        location = f"{plugin_id}.{name}"
        assert re.search(r"[\u4e00-\u9fff]", field.get("title", "")), location
        if description := field.get("description"):
            assert re.search(r"[\u4e00-\u9fff]", description), location
            assert not re.search(
                r"Device Key|Cloudflare Tunnel Token|\b(?:active|timeSensitive|passive)=",
                description,
            ), location
        for options in (field, field.get("items", {})):
            if "enum" not in options:
                continue
            labels = options["x-enum-labels"]
            assert set(labels) == set(options["enum"]), location
            assert all(re.search(r"[\u4e00-\u9fff]", label) for label in labels.values()), location


@pytest.mark.parametrize("path", sorted((REPO / "plugins").glob("*/plugin.json")))
def test_plugin_tools_use_secondary_exposure_and_fit_full_name(path):
    manifest = load_manifest(path.parent)
    for tool in manifest.get("tools", []):
        assert tool["exposure"] == "secondary"
        assert len(f"plugin__{manifest['id']}__{tool['name']}") <= 64


def test_projects_registry_archive_installs_and_loads(root):
    async def check():
        host = await new_host(root)
        try:
            instance = await enable(host, DEV_PROJECTS, "registry")
            assert instance is not None
            files = host.get(DEV_PROJECTS).files
            assert b"send_thread_turn" in files["projects/desktop_bridge.py"]
            assert b"projects-v2.sqlite3" in files["projects/host.py"]
            for period, key, start in (
                ("daily", "2026-12-20", "2026-12-19"),
                ("weekly", "2026-W51", "2026-12-14"),
            ):
                section, = await host.collect_briefing_sections(
                    period_type=period,
                    period_key=key,
                    start_date=start,
                    end_date="2026-12-20",
                    plugin_id=DEV_PROJECTS,
                )
                assert section["status"] == "empty"
                assert section["title"] == "研发项目"
                assert section["icon"] == "folder-git-2"
                assert section["sparkline"] is None
        finally:
            await host.close()

    asyncio.run(check())


def test_registry_integrity_and_reproducibility(source_registry):
    assert version_key(HOST_VERSION) >= version_key("1.8.1")
    spec = importlib.util.spec_from_file_location(
        "build_registry", REPO / "scripts/build_registry.py"
    )
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    raw = source_registry.read_bytes()
    assert json.loads(raw)["registry_version"] == "1.0"
    entries = installer.registry_entries(raw)
    assert set(entries) == PLUGIN_IDS
    for key, item in entries.items():
        package = REPO / "plugins" / key
        manifest = load_manifest(package)
        schema, minimum = CONTRACT_VERSIONS[key]
        assert manifest["schema_version"] == schema
        assert manifest["min_pa_version"] == item["min_pa_version"] == minimum
        assert manifest["runtime"]["type"] == item["runtime_type"]
        data = (source_registry.parent / item["download_url"]).read_bytes()
        assert builder.build_archive(package) == data
        assert manifest["version"] == item["latest_version"]
        if key == BARK:
            fields = manifest["config_schema"]["properties"].values()
            assert {
                field["x-group"] for field in fields if field.get("x-collapsed")
            } == {
                "通知样式",
                "免打扰与触发规则",
            }
        assert hashlib.sha256(data).hexdigest() == item["sha256"]
        archived = installer.pick_package(installer.archive_files(data), key)[1]
        assert all(
            not rel.startswith("ui_src/") and "/ui_src/" not in rel
            for rel in archived
        )
        expected = {
            rel: content
            for rel, content in installer.package_files(package).items()
            if not rel.startswith("ui_src/") and "/ui_src/" not in rel
        }
        assert archived == expected
        if key == DEV_PROJECTS:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                member = archive.getmember(f"{key}/desktop_app_server.mjs")
                assert member.mode == 0o755


def test_archive_builder_keeps_published_versions_immutable(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "build_registry", REPO / "scripts/build_registry.py"
    )
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    dist = tmp_path / "dist"
    dist.mkdir()
    previous = dist / "published.tar.gz"
    previous.write_bytes(b"immutable")
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    monkeypatch.setattr(builder, "DIST", dist)
    monkeypatch.setattr(builder, "_collect_outputs", lambda: (
        {"new.tar.gz": b"new", previous.name: b"replacement"}, "registry",
    ))
    with pytest.raises(ValueError, match="不可覆盖"):
        builder.build()
    assert previous.read_bytes() == b"immutable"
    assert not (dist / "new.tar.gz").exists()
    assert not (tmp_path / "registry.json").exists()


def test_archive_check_rejects_latest_archive_symlink(tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location(
        "build_registry", REPO / "scripts/build_registry.py"
    )
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    dist = tmp_path / "dist"
    dist.mkdir()
    archive = tmp_path / "archive.tar.gz"
    archive.write_bytes(b"latest")
    (dist / archive.name).symlink_to(archive)
    (tmp_path / "registry.json").write_text("registry")
    monkeypatch.setattr(builder, "ROOT", tmp_path)
    monkeypatch.setattr(builder, "DIST", dist)
    monkeypatch.setattr(builder, "_collect_outputs", lambda: (
        {archive.name: b"latest"}, "registry",
    ))
    assert builder.check() == 1
    assert "dist/archive.tar.gz" in capsys.readouterr().err


@pytest.mark.parametrize(("plugin_id", "old_host"), [(APPLE, "1.4.0"), (DEV_PROJECTS, "1.8.0")])
def test_latest_packages_reject_older_hosts(plugin_id, old_host, monkeypatch):
    monkeypatch.setattr(plugin_manifest, "HOST_VERSION", old_host)
    with pytest.raises(ValueError, match="宿主版本过低"):
        load_manifest(REPO / "plugins" / plugin_id)


def test_health_registry_archive_installs_and_loads(root):
    async def scenario():
        host = await new_host(root)
        try:
            await enable(host, APPLE, "registry")
            package = host.get(APPLE)
            assert package.manifest["version"] == load_manifest(
                REPO / "plugins" / APPLE
            )["version"]
            assert package.manifest == json.loads(package.files["plugin.json"])
        finally:
            await host.close()

    asyncio.run(scenario())


def test_projects_manifest_contract():
    package = REPO / "plugins" / DEV_PROJECTS
    manifest = load_manifest(package)
    assert manifest["min_pa_version"] == "1.8.1"
    assert manifest["version"] == "2.6.8" and manifest["schema_version"] == "2.0"
    assert "briefing" not in manifest and "briefing" not in manifest["capabilities"]
    assert set(manifest["digest"]["scopes"]) == {"daily", "weekly", "dreaming"}
    assert manifest["digest"]["scopes"]["dreaming"]["sensitivity"] == "normal"
    assert next(slot for slot in manifest["ui_slots"] if slot["slot"] == "workspace.nav")["isolation"] == "trusted_esm"
    assert set(manifest["permissions"]) == {
        "storage:own",
        "runtime:invoke",
        "runtime:owner",
        "runtime:repository",
        "runtime:codex_history",
        "continuation:signal",
        "attention:publish",
        "network:loopback",
        "events:subscribe:forge_collab.batch_ready",
        "events:subscribe:forge_collab.match_requested",
        "events:subscribe:forge_collab.intake_requested",
        "events:publish:dev_projects.match_resolved",
        "events:publish:dev_projects.intake_resolved",
        "events:subscribe:forge_collab.watches_updated",
        "events:publish:dev_projects.delivery_settled",
        "events:publish:dev_projects.watch_requested",
        "events:publish:dev_projects.unwatch_requested",
        "events:publish:dev_projects.branch_watch_requested",
    }
    hooks = {hook["event"]: hook for hook in manifest["hooks"]}
    assert hooks["forge_collab.batch_ready"]["handler"] == "on_forge_batch"
    assert hooks["forge_collab.watches_updated"]["handler"] == "on_forge_watches_updated"
    assert set(hooks["forge_collab.watches_updated"]["receipt_for"]) == {
        "dev_projects.delivery_settled",
        "dev_projects.watch_requested", "dev_projects.unwatch_requested", "dev_projects.branch_watch_requested",
    }
    assert manifest["runtime"]["timeout_sec"] == 60
    assert manifest["tools"]
    fields = manifest["config_schema"]["properties"]
    assert all(field.get("x-tier") == "advanced" for field in fields.values())
    actions = {
        action["id"]: action for slot in manifest["ui_slots"] for action in slot.get("actions", [])
    }
    assert set(actions) == {"probe_desktop", "sync_copilot_bridge"}
    assert "x-visible-when" not in actions["probe_desktop"]
    assert actions["sync_copilot_bridge"]["x-visible-when"] == {"copilot_bridge_enabled": [True]}
    assert not fields["copilot_bridge_enabled"]["default"]
    assert not fields["codex_desktop_sync"]["default"]
    docs = manifest["docs"]["entry"]
    assert docs == "docs/guide.md" and (package / "README.md").is_file()
    guide = (package / docs).read_text()
    previews = set(re.findall(r"\]\((owner-[a-z-]+\.png)\)", guide))
    assert previews == {f"owner-{device}-{theme}.png"
                        for device in ("desktop", "phone") for theme in ("light", "dark")}
    for name in previews:
        image = (package / docs).with_name(name).read_bytes()
        assert image.startswith(b"\x89PNG\r\n\x1a\n") and len(image) <= 1024 * 1024
        width, height = struct.unpack(">II", image[16:24])
        assert width == (390 if "phone" in name else 1280) and height > 0


def test_published_registry_references_valid_archives(source_registry):
    raw = (REPO / "registry.json").read_bytes()
    assert raw == source_registry.read_bytes()
    assert json.loads(raw)["registry_version"] == "1.0"
    entries = installer.registry_entries(raw)
    assert set(entries) == PLUGIN_IDS
    for key, item in entries.items():
        data = (REPO / item["download_url"]).read_bytes()
        assert data == (source_registry.parent / item["download_url"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == item["sha256"]
        _, files = installer.pick_package(installer.archive_files(data), key)
        manifest = json.loads(files["plugin.json"])
        schema, minimum = CONTRACT_VERSIONS[key]
        assert manifest["schema_version"] == schema
        assert manifest["min_pa_version"] == item["min_pa_version"] == minimum
        assert manifest["runtime"]["type"] == item["runtime_type"]
        assert manifest["version"] == item["latest_version"]


def test_registry_rejects_duplicate_entries():
    index = json.loads((REPO / "registry.json").read_bytes())
    index["plugins"].append(index["plugins"][0])
    with pytest.raises(installer.SourceError):
        installer.registry_entries(json.dumps(index))


@pytest.mark.parametrize("kind", ["local", "registry"])
def test_host_installation_for_settings_plugins(root, kind):
    async def scenario():
        host = await new_host(root)
        try:
            assert {
                item["id"] for item in await host.registry(str(REPO / "registry.json"))
            } == PLUGIN_IDS
            await enable(host, BARK, kind)
            webhook = await enable(host, WEBHOOK_NOTIFY, kind)
            assert host.channel(webhook, "webhook_multi_notify") is webhook
            providers = await enable(host, CUSTOM_PROVIDERS, kind)
            assert providers.get_status_panel()["summary"] == "已接入 0 个模型服务"
            assert host.get(CUSTOM_PROVIDERS).origin["kind"] == kind
            tunnel = await enable(host, TUNNEL, kind)
            assert len(tunnel.get_status_panel()["checklist"]) == 6
            assert host.get(TUNNEL).origin["kind"] == kind
            assert host.get(BARK).origin["kind"] == kind
        finally:
            await host.close()

    asyncio.run(scenario())


def test_bark_sends_mock_notification(root, monkeypatch):
    async def scenario():
        host = await new_host(root)
        try:
            bark = await enable(host, BARK)
            key = "test-device-key-9087"
            await host.configure(
                BARK, {"device_key": key, "quiet_hours_enabled": False}, []
            )
            seen = []

            def request_handler(request):
                seen.append((request.url.host, json.loads(request.content)))
                return httpx.Response(200, json={"code": 200})

            mock_outbound(monkeypatch, bark.ctx.http, request_handler, dns={"api.day.app": ["1.1.1.1"]})
            result = await host.action(BARK, "test_connection")
            assert result["ok"]
            assert seen[0][0] == "api.day.app"
            assert seen[0][1]["device_key"] == key
            assert seen[0][1]["title"] == "Neko 测试通知"
            assert key not in json.dumps(host.public(host.get(BARK)))
            assert key not in (root / "plugin_data" / BARK / "config.json").read_text()
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("server_url", ["http://127.0.0.1:8080", "https://bark.lan"])
def test_bark_retries_only_connection_failures_on_self_hosted_servers(root, monkeypatch, server_url):
    async def scenario():
        host = await new_host(root)
        try:
            bark = await enable(host, BARK)
            await host.configure(BARK, {"server_url": server_url, "device_key": "test-device-key"}, [])
            requests = []
            failure = httpx.ConnectError

            def send(request):
                requests.append(str(request.url))
                if len(requests) == 1:
                    raise failure("mock transport failure")
                return httpx.Response(200, json={"code": 200})

            mock_outbound(monkeypatch, bark.ctx.http, send, dns={"bark.lan": ["192.168.1.30"]})
            assert (await host.action(BARK, "test_connection"))["ok"]
            assert requests == [server_url + "/push"] * 2
            failure = httpx.ReadTimeout
            requests.clear()
            result = await host.action(BARK, "test_connection")
            assert not result["ok"] and "超时" in result["error"]
            assert requests == [server_url + "/push"]
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.fixture
def bark_delivery_root(root):
    # Give Bark's own deduplication the same inputs at any time of day.
    storage.set_settings(
        {
            "delivery_quiet_enabled": "false",
            "delivery_dedup_hours": "0",
            "delivery_daily_preset": "relaxed",
        }
    )
    return root


def test_bark_event_prefixes_groups_and_attention_dedup(bark_delivery_root, monkeypatch):
    async def scenario():
        host = await new_host(bark_delivery_root)
        try:
            bark = await enable(host, BARK)
            await host.configure(
                BARK,
                {
                    "device_key": "test-device-key-9087",
                    "quiet_hours_enabled": False,
                    "subscribed_events": [
                        "subtask.completed",
                        "subtask.failed",
                        "subtask.stalled",
                        "approval.required",
                        "todo.due",
                        "echo.due",
                        "dreaming.report_ready",
                    ],
                },
                [],
            )
            seen = []

            def request_handler(request):
                seen.append(json.loads(request.content))
                return httpx.Response(200, json={"code": 200})

            mock_outbound(monkeypatch, bark.ctx.http, request_handler, dns={"api.day.app": ["1.1.1.1"]})
            task = {
                "subtask_id": 9,
                "attempt": 1,
                "title": "配置检查",
                "duration_sec": 2,
            }
            assert await bark.on_event("subtask.completed", task) is None
            partial = {
                **task,
                "closeout_status": "partial",
                "attention_reason": "待部署",
                "summary": "改动已合入",
            }
            await bark.on_event("subtask.completed", partial)
            await bark.on_event("subtask.completed", partial)
            await bark.on_event(
                "subtask.completed",
                {**task, "attempt": 2, "needs_attention": True, "summary": "待复验"},
            )
            await bark.on_event(
                "subtask.completed", {**task, "attempt": 3, "duration_sec": 31}
            )
            await bark.on_event("subtask.failed", {**task, "error": "测试失败"})
            await bark.on_event("subtask.stalled", {**task, "idle_sec": 120})
            decision = {"message_id": 9, "title": "部署时间", "summary": "今天部署吗？"}
            await bark.on_event("decision.required", decision)
            await bark.on_event("decision.required", decision)
            await bark.on_event(
                "approval.required",
                {"approval_id": "a1", "tool_name": "shell", "summary": "等待授权"},
            )
            await bark.on_event(
                "echo.due",
                {"echo_id": 1, "due_date": "2026-12-18", "decision_quote": "回顾目标"},
            )
            await bark.on_event(
                "dreaming.report_ready", {"day": "2026-12-18", "summary": "整理完成"}
            )
            await bark.on_event(
                "todo.due", {"task_id": 1, "day": "2026-12-18", "content": "领取快递"}
            )
            assert [(item["title"], item["group"], item["level"]) for item in seen] == [
                ("[需确认] 配置检查", "Neko · 需确认", "timeSensitive"),
                ("[需确认] 配置检查", "Neko · 需确认", "timeSensitive"),
                ("[任务完成] 配置检查", "Neko · 任务", "active"),
                ("[任务失败] 配置检查", "Neko · 任务", "timeSensitive"),
                ("[任务卡住] 配置检查", "Neko · 任务", "timeSensitive"),
                ("[需确认] 部署时间", "Neko · 需确认", "timeSensitive"),
                ("[安全审批] 需要你的确认", "Neko · 审批", "timeSensitive"),
                ("[复盘] 决策复盘已到期", "Neko · 复盘", "active"),
                ("[手记] 夜间整理手记已生成", "Neko · 手记", "passive"),
                ("[待办提醒]", "Neko · 待办", "active"),
            ]
            assert [item["body"] for item in seen[:2]] == ["待部署", "待复验"]
            assert seen[-1]["body"] == "领取快递"
            await host.configure(
                BARK,
                {"notify_pending_decisions": False, "default_group": "长" * 32},
                [],
            )
            assert (
                await bark.on_event("decision.required", {**decision, "message_id": 10})
                is None
            )
            await bark.on_event("subtask.completed", {**partial, "attempt": 4})
            assert seen[-1]["group"] == "长" * 26 + " · 需确认"
        finally:
            await host.close()

    asyncio.run(scenario())


def test_bark_todo_dedup_keeps_legacy_and_distinct_due_times(
    bark_delivery_root, monkeypatch
):
    async def scenario():
        host = await new_host(bark_delivery_root)
        try:
            bark = await enable(host, BARK)
            await host.configure(
                BARK,
                {"device_key": "test-device-key-9087", "quiet_hours_enabled": False},
                [],
            )
            seen = []

            def request_handler(request):
                seen.append(json.loads(request.content))
                return httpx.Response(200, json={"code": 200})

            mock_outbound(monkeypatch, bark.ctx.http, request_handler, dns={"api.day.app": ["1.1.1.1"]})
            day = "2026-12-18"
            due = f"{day}T14:00:00"
            moved = f"{day}T16:00:00"
            todo = {"task_id": 1, "day": day, "content": "领取快递"}
            for data in (todo, {**todo, "due_at": due}, {**todo, "due_at": moved}):
                await bark.on_event("todo.due", data)
                await bark.on_event("todo.due", data)
            await bark.on_event(
                "todo.due", {**todo, "due_at": due, "dedup_key": "custom"}
            )
            await bark.on_event(
                "todo.due", {"content": todo["content"], "dedup_key": "custom"}
            )
            assert len(seen) == 4
            with storage.database() as db:
                assert {
                    row["dedup_key"]
                    for row in db.execute("SELECT dedup_key FROM plugin_delivery_log")
                } == {
                    "custom",
                    f"todo:1:{day}",
                    f"todo:1:{due}",
                    f"todo:1:{moved}",
                }
        finally:
            await host.close()

    asyncio.run(scenario())


def test_bark_preserves_host_dedup_keys_and_distinguishes_quiet_hours(bark_delivery_root, monkeypatch):
    import sys

    async def scenario():
        host = await new_host(bark_delivery_root)
        try:
            bark = await enable(host, BARK)
            await host.configure(
                BARK, {"device_key": "test-device-key-9087", "quiet_hours_enabled": True}, [],
            )
            module = sys.modules[type(bark).__module__]
            monkeypatch.setattr(module, "in_quiet_hours", lambda *_: True)
            message = NotificationMessage("检查", "测试")
            result = await bark.send(message)
            assert result.ok and result.status == "quiet_hours_suppressed"
            assert result.suppressed_by == "plugin"
            result = module.normalize(DeliveryResult(True, bark.channel_id, skipped_reason="gate:quiet_hours_feed"))
            assert result.status == "quiet_hours_suppressed" and result.suppressed_by == "host"
            assert module.event_key("approval.required", {"dedup_key": "  approval-issued:42  "}) == "approval-issued:42"
            tool, = load_manifest(REPO / "plugins" / BARK)["tools"]
            assert tool["risk_level"] == "L2" and tool["side_effect"] == "external_write" and tool["uses_network"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_apple_health_tutorial_assets_are_packaged(source_registry):
    import re
    from pathlib import PurePosixPath

    from backend.plugins.manifest import markdown_path

    entries = installer.registry_entries(source_registry.read_bytes())
    archive = (source_registry.parent / entries[APPLE]["download_url"]).read_bytes()
    _, files = installer.pick_package(installer.archive_files(archive), APPLE)
    manifest = json.loads(files["plugin.json"])
    assert manifest["min_pa_version"] == "1.5.0"
    assert [s["slug"] for s in manifest["bundled_skills"]] == [
        "health-daily-coach",
        "health-weekly-review",
    ]
    assert "views.py" in files
    assert (
        manifest["config_schema"]["properties"]["shortcut_install_url"]["default"]
        == "https://www.icloud.com/shortcuts/964ae16fddc2493496b65bbef2d4d562"
    )
    assert "skills/health-daily-coach.md" in files
    assert "skills/health-weekly-review.md" in files
    docs = manifest["docs"]
    paths = {docs["entry"], *(topic["path"] for topic in docs["topics"])}
    assert paths == {
        "docs/index.md",
        "docs/webdav.md",
        "docs/webhook.md",
    }
    assert all(markdown_path(path) and path in files for path in paths)
    assets = {
        (PurePosixPath(path).parent / ref).as_posix()
        for path in paths
        for ref in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", files[path].decode())
    }
    expected_assets = {
        f"docs/assets/{name}.webp"
        for name in (
            "webdav-form-mapping",
            "webhook-tunnel-flow",
            "neko-sync-verify-card",
        )
    }
    assert assets == expected_assets
    packaged_images = {
        name for name in files if name.startswith("docs/assets/") and name.endswith(".webp")
    }
    assert packaged_images == expected_assets
    assert all(asset in files for asset in assets)
    assert "docs/assets/README.md" in files
    assert not any(name.startswith("templates/") for name in files)
