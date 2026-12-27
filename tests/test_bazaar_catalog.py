import hashlib
import importlib
import io
import json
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
    assert len(plugins) == 6
    for entry in plugins:
        package = REPO / "plugins" / entry["id"]
        manifest = json.loads((package / "plugin.json").read_text())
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


def test_downloads_paginate_aggregate_and_fall_back(catalog, monkeypatch):
    def asset(name, count):
        return {"name": name, "download_count": count, "state": "uploaded"}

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
        ],
    }

    def mock_request(request, timeout):
        assert timeout == 5
        assert request.get_header("Authorization") == "Bearer test-token"
        key = request.full_url.removeprefix("https://api.github.com/repos/owner/repo/")
        if key not in pages:
            raise URLError("unavailable")
        return io.BytesIO(json.dumps(pages[key]).encode())

    monkeypatch.setattr(catalog, "urlopen", mock_request)
    plugins = catalog.collect_plugins()
    assert catalog.release_downloads("owner/repo", "test-token", plugins) == {
        apple: 20,
        bark: 0,
    }
    del pages["releases/20/assets?per_page=100&page=1"]
    assert catalog.release_downloads("owner/repo", "test-token", plugins) == {}
    pages["releases?per_page=100&page=1"] = []
    assert catalog.release_downloads("owner/repo", "test-token", plugins) == {}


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
    for field, value in (
        ("summary", "stale"),
        ("downloads", True),
        ("downloads", -1),
        ("downloads", 2),
    ):
        data = json.loads(snapshot)
        data["plugins"][0][field] = value
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        assert catalog.main(["--check"]) == 1
