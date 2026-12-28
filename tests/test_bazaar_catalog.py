import hashlib
import importlib
import io
import json
import re
from pathlib import Path
from urllib.error import URLError

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    return importlib.import_module("build_catalog")


@pytest.fixture
def registry(catalog):
    return importlib.import_module("build_registry")


def test_registry_metadata_and_published_archive_guard(registry, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    manifest_path = tmp_path / "plugins/example/plugin.json"
    manifest_path.parent.mkdir(parents=True)
    manifest = {
        "id": "example",
        "version": "1.0.0",
        "name": "Example",
        "description": "Demo",
        "license": "MIT",
        "min_pa_version": "1.3.0",
        "runtime": {"type": "python_inproc"},
        "permissions": {"network": ["example.org"]},
        "capabilities": ["tools", "ui_entry"],
    }
    manifest_path.write_text(json.dumps(manifest))
    monkeypatch.setattr(registry, "ROOT", tmp_path)
    monkeypatch.setattr(registry, "PACKAGES", manifest_path.parent.parent)
    monkeypatch.setattr(registry, "DIST", dist)
    registry.build()
    archive = dist / "example-1.0.0.tar.gz"
    snapshot = archive.read_bytes()
    initial_stat = archive.stat()
    index = tmp_path / "registry.json"
    index_text = index.read_text()
    assert json.loads(index_text) == {
        "registry_version": "1.0",
        "plugins": [
            {
                "id": "example",
                "name": "Example",
                "description": "Demo",
                "author": "Browallia",
                "license": "MIT",
                "latest_version": "1.0.0",
                "min_pa_version": "1.3.0",
                "runtime_type": "python_inproc",
                "download_url": "dist/example-1.0.0.tar.gz",
                "sha256": hashlib.sha256(snapshot).hexdigest(),
                "permissions": manifest["permissions"],
                "capabilities": manifest["capabilities"],
            }
        ],
    }
    registry.build()
    assert registry.check() == 0
    manifest["permissions"] = ["storage:own"]
    manifest["author"] = {"name": "Example Author", "url": "https://example.org"}
    entry = registry.registry_entry(manifest, "test-hash")
    assert entry["author"] == "Example Author"
    assert entry["permissions"] == ["storage:own"]
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="不可覆盖"):
        registry.build()
    assert archive.read_bytes() == snapshot
    assert archive.stat().st_mtime_ns == initial_stat.st_mtime_ns
    assert index.read_text() == index_text
    assert registry.check() == 1


def test_catalog_locales_use_manifest_permissions_and_published_release(catalog):
    plugins = catalog.collect_plugins()
    manifests = sorted(p.parent.name for p in (REPO / "plugins").glob("*/plugin.json"))
    assert manifests and sorted(entry["id"] for entry in plugins) == manifests
    readme_releases = {
        plugin_id: (version, minimum)
        for plugin_id, version, minimum in re.findall(
            r"\(plugins/([^/]+)/README\.md\) \| `([^`]+)` \| `([^`]+)` \|",
            (REPO / "README.md").read_text(),
        )
    }
    assert sorted(readme_releases) == manifests
    for entry in plugins:
        package = REPO / "plugins" / entry["id"]
        manifest = json.loads((package / "plugin.json").read_text())
        assert readme_releases[entry["id"]] == (manifest["version"], manifest["min_pa_version"])
        assert {k: v for k, v in entry.items() if k not in {"id", "i18n"}} == entry[
            "i18n"
        ]["zh-CN"]
        for locale in ("zh-CN", "en"):
            fields = entry["i18n"][locale]
            assert fields.keys() == entry["i18n"]["zh-CN"].keys()
            assert [
                text.split(" — ")[0] for text in fields["permissions_summary"]
            ] == manifest["permissions"]
            assert fields["version"] == manifest["version"]
            assert fields["min_pa_version"] == manifest["min_pa_version"]
            assert fields["author"] == manifest["author"]["name"]
            assert fields["official"] is True
            assert fields["readme_url"].endswith(f"/{entry['id']}/README.md")
            page = manifest.get("docs", {}).get("entry", "README.md")
            if entry["id"].endswith("custom-theme"):
                page = "docs/washi-matcha.md"
            assert fields["docs_url"].endswith(f"/{entry['id']}/{page}")
            assert not fields["download_url"].startswith("dist/")
    with pytest.raises(ValueError, match="缺少双语权限说明"):
        catalog.permission_summaries(["unknown:permission"], "en")


@pytest.mark.parametrize("docs_page", [None, "docs/index.md"])
def test_catalog_docs_null(catalog, monkeypatch, docs_page):
    plugin_id = "neko-plugin-apple-health"
    load = catalog._load

    def load_with_null_docs(path):
        data = load(path)
        if path == REPO / "plugins" / plugin_id / "plugin.json":
            data["docs"] = None
        if path == REPO / "scripts/catalog_metadata.json" and docs_page is not None:
            data["plugins"][plugin_id]["docs_page"] = docs_page
        return data

    monkeypatch.setattr(catalog, "_load", load_with_null_docs)
    entry = next(entry for entry in catalog.collect_plugins() if entry["id"] == plugin_id)
    page = docs_page or "README.md"
    expected_url = f"{catalog.SOURCE}/blob/main/plugins/{plugin_id}/{page}"
    assert entry["docs_url"] == expected_url
    assert all(fields["docs_url"] == expected_url for fields in entry["i18n"].values())


@pytest.mark.parametrize("page", ["../../README.md", "notes.txt"])
def test_doc_url_rejects_outside_package_and_non_markdown(
    catalog, monkeypatch, tmp_path, page
):
    monkeypatch.setattr(catalog, "ROOT", tmp_path)
    package = tmp_path / "plugins/example"
    package.mkdir(parents=True)
    (tmp_path / "README.md").write_text("Outside the plugin")
    (package / "notes.txt").write_text("Not Markdown")
    with pytest.raises(ValueError, match="无效的文档链接"):
        catalog._doc_url(package, page)


@pytest.mark.parametrize(
    ("permission", "zh", "en"),
    [
        (
            "runtime:owner",
            "在插件的独立会话中运行和查询任务。",
            "Runs and lists tasks in the plugin's isolated sessions.",
        ),
        (
            "runtime:repository",
            "查看本地 Git 仓库的分支、提交和修改状态。",
            "Reads branches, commits, and change status in local Git repositories.",
        ),
        (
            "runtime:codex_history",
            "只读查看用户指定的本机 Codex 会话历史。",
            "Reads local Codex history for sessions specified by the user.",
        ),
        (
            "events:publish:forge_collab.review_ready",
            "向已订阅的插件发布 forge_collab.review_ready 事件。",
            "Publishes forge_collab.review_ready events to subscribed plugins.",
        ),
        (
            "continuation:signal",
            "向主会话报告已授权等待事项的结果，或撤回等待。",
            "Reports results of authorized waits to the main session or withdraws them.",
        ),
    ],
)
def test_permission_summaries_cover_host_baseline(catalog, permission, zh, en):
    assert catalog.permission_summaries([permission], "zh-CN") == [f"{permission} — {zh}"]
    assert catalog.permission_summaries([permission], "en") == [f"{permission} — {en}"]


@pytest.mark.parametrize("permission", ["events:subscribe:", "events:publish:"])
def test_permission_summaries_reject_empty_scope(catalog, permission):
    with pytest.raises(ValueError, match=f"缺少双语权限说明：{permission}"):
        catalog.permission_summaries([permission], "en")


def test_downloads_paginate_aggregate_and_fall_back(catalog, monkeypatch, capsys):
    def asset(name, count, state="uploaded"):
        return {"name": name, "download_count": count, "state": state}

    apple = "neko-plugin-apple-health"
    bark = "neko-plugin-bark"
    pages = {
        "releases?per_page=100&page=1": [{"draft": True}] * 99 + [{"id": 10}],
        "releases/10/assets?per_page=100&page=1": [asset("irrelevant.zip", 500)] * 99
        + [asset(f"{apple}-0.1.0.tar.gz", 11)],
        "releases/10/assets?per_page=100&page=2": [asset(f"{bark}-0.2.1.tar.gz", 0)],
        "releases?per_page=100&page=2": [{"id": 20}],
        "releases/20/assets?per_page=100&page=1": [
            asset(f"{apple}-0.7.3.tar.gz", 9),
            asset(f"{apple}-9.9.9.tar.gz", 1000),
            asset(f"{apple}-0.7.3.tar.gz", 120, state="starter"),
        ],
    }

    def mock_request(request, timeout):
        assert timeout == 5
        assert request.get_header("Authorization") == "Bearer test-token"
        key = request.full_url.removeprefix("https://api.github.com/repos/owner/repo/")
        if key not in pages:
            raise URLError("unavailable: test-token")
        return io.BytesIO(json.dumps(pages[key]).encode())

    monkeypatch.setattr(catalog, "urlopen", mock_request)
    plugins = catalog.collect_plugins()
    assert catalog.release_downloads("owner/repo", "test-token", plugins) == {
        apple: 20,
        bark: 0,
    }
    assert capsys.readouterr().err == ""
    del pages["releases/20/assets?per_page=100&page=1"]
    assert catalog.release_downloads("owner/repo", "test-token", plugins) == {}
    warning = capsys.readouterr().err
    assert "warning: GitHub Releases API query failed (URLError)" in warning
    assert "setting downloads to null" in warning
    assert "test-token" not in warning
    pages["releases?per_page=100&page=1"] = []
    assert catalog.release_downloads("owner/repo", "test-token", plugins) == {}
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("repo", ["owner/.", "owner/.."])
def test_catalog_cli_rejects_github_repo_dot_segments(catalog, capsys, repo):
    with pytest.raises(SystemExit) as error:
        catalog.main(["--github-repo", repo, "--check"])
    assert error.value.code == 2
    assert "--github-repo must be OWNER/REPO" in capsys.readouterr().err


def test_catalog_cli_offline_check_detects_drift(catalog, monkeypatch, tmp_path):
    collect = catalog.collect_plugins
    # Keep inputs in the repository; send only the CLI's output to the test path.
    plugins = collect()
    monkeypatch.setattr(catalog, "collect_plugins", lambda: plugins)
    monkeypatch.setattr(catalog, "ROOT", tmp_path)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    seen = []

    def download(repo, token, plugins):
        seen.append((repo, token))
        return {plugins[0]["id"]: 17}

    monkeypatch.setattr(catalog, "release_downloads", download)
    assert catalog.main([]) == 0
    path = tmp_path / "catalog.json"
    assert all(
        entry["downloads"] is None for entry in json.loads(path.read_text())["plugins"]
    )
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    assert catalog.main([]) == 0
    assert catalog.main(["--github-repo", "owner/repo"]) == 0
    snapshot = path.read_text()
    assert catalog.main(["--check"]) == 0
    assert seen == [(catalog.REPO, "test-token"), ("owner/repo", "test-token")]
    assert path.read_text() == snapshot
    for locale, field, value in (
        (None, "summary", "stale"),
        (None, "downloads", True),
        (None, "downloads", -1),
        (None, "downloads", 2),
        ("en", "summary", "stale"),
        ("en", "downloads", 2),
    ):
        data = json.loads(snapshot)
        entry = data["plugins"][0]
        fields = entry if locale is None else entry["i18n"][locale]
        fields[field] = value
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        assert catalog.main(["--check"]) == 1
