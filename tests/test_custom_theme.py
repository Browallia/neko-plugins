import asyncio
import json
import re
from pathlib import PurePosixPath

import pytest
from conftest import CUSTOM_THEME, REPO, new_host

from backend.plugins import docs, installer, manifest, theme_validator

PACKAGE = REPO / "plugins" / CUSTOM_THEME
GUIDE = "docs/washi-matcha.md"
PALETTE = "custom-theme"
PREVIEWS = {
    "docs/assets/washi-matcha-desktop.webp",
    "docs/assets/washi-matcha-mobile.webp",
}
COLOR_FIELDS = {
    "主强调色": "--accent-primary",
    "页面底色": "--bg-canvas",
    "我的消息气泡": "--bg-user-bubble",
    "标题文字": "--text-primary",
    "正文文字": "--text-body",
    "卡片底色": "--bg-surface",
    "主要按钮": "--accent-button",
    "按钮文字": "--on-accent",
}


def test_manifest_is_an_unmodified_static_tide_base():
    metadata = manifest.load_manifest(PACKAGE)
    assert metadata["schema_version"] == "2.0"
    assert metadata["id"] == PACKAGE.name
    assert metadata["min_pa_version"] == "1.5.0"
    assert metadata["runtime"] == {"type": "static_theme"}
    assert metadata["capabilities"] == ["theme"]
    assert metadata["permissions"] == []
    assert not {"tools", "api", "config_schema", "docs"} & metadata.keys()
    assert all(
        not path.is_symlink()
        and path.suffix.lower() not in {".py", ".pyw", ".pyc", ".pyo"}
        for path in PACKAGE.rglob("*")
    )

    files = installer.package_files(PACKAGE)
    palettes = theme_validator.normalize_theme(metadata["theme"])
    assert theme_validator.validate_files(palettes, files, CUSTOM_THEME) == {}
    (default,) = theme_validator.compile_theme(palettes, {})
    assert default["id"] == PALETTE
    assert default["extends"] == "tide"
    assert default["tokens"] == {"light": {}, "dark": {}}
    assert default["fonts"] == [] and default["assets"] == {}
    assert default["thinking"] == {"preset": "cat", "lines": []}
    assert default["motion"] == "default"
    assert "custom_css" not in default and "has_package_styles" not in default
    assert default["contrast_warnings"] == []


def test_requires_neko_1_5(monkeypatch):
    monkeypatch.setattr(manifest, "HOST_VERSION", "1.4.0")
    with pytest.raises(ValueError, match="宿主版本过低"):
        manifest.load_manifest(PACKAGE)


@pytest.mark.parametrize(("override", "error"), [
    ({"permissions": ["storage:own"]}, "仅允许 theme 能力及空权限"),
    ({"capabilities": ["theme", "tools"]}, "仅允许 theme 能力及空权限"),
    ({"runtime": {"type": "static_theme", "entry": "plugin:Theme"}}, "禁止声明入口"),
])
def test_static_theme_cannot_acquire_python_or_permissions(tmp_path, override, error):
    metadata = json.loads((PACKAGE / "plugin.json").read_bytes())
    package = tmp_path / PACKAGE.name
    package.mkdir()
    (package / "plugin.json").write_text(json.dumps({**metadata, **override}))
    with pytest.raises(ValueError, match=error):
        manifest.load_manifest(package)


def test_guide_links_to_real_documentation_images():
    files = installer.package_files(PACKAGE)
    installer.validate_doc_sizes(files)
    assert f"]({GUIDE})" in files["README.md"].decode()
    refs = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", files[GUIDE].decode())
    paths = {(PurePosixPath(GUIDE).parent / ref).as_posix() for ref in refs}
    assert paths == PREVIEWS
    assert {path for path in files if path.startswith("docs/assets/")} == paths
    assert {path for path in files if docs.asset_type(path)} == paths
    assert not any(path.lower().endswith(".svg") for path in files)
    for path in paths:
        assert re.fullmatch(r"docs/assets/[a-z0-9-]+\.webp", path)
        assert 0 < len(files[path]) <= docs.MAX_ASSET_BYTES
        assert docs.matches_magic(files[path], docs.asset_type(path))
    assert sum(len(files[path]) for path in paths) <= docs.MAX_ASSETS_BYTES


def test_registry_install_and_tutorial_save_reset_without_python(root):
    async def scenario():
        host = await new_host(root)
        try:
            state = await host.external(
                "registry", str(REPO / "registry.json"), CUSTOM_THEME
            )
            assert state["requires_trust"] and not state["enabled"]
            active = await host.enable(
                CUSTOM_THEME, True, state["fingerprint"], confirm=True
            )
            assert active["status"] == "active"
            package = host.get(CUSTOM_THEME)
            assert package.instance is package.modules is package.worker is None
            (default,) = host.themes()[0]["palettes"]
            assert default["contrast_warnings"] == []

            guide = await host.read_doc(CUSTOM_THEME, path=GUIDE)
            assert guide["base_dir"] == "docs"
            for path in PREVIEWS:
                assert await host.read_doc_asset(CUSTOM_THEME, path) == (
                    package.files[path],
                    "image/webp",
                )

            text = guide["content"]
            rows = dict(
                (label, (light, dark))
                for label, light, dark in re.findall(
                    r"^\| ([^|]+?) \| `(#\w{6})` \| `(#\w{6})` \|$", text, re.MULTILINE
                )
            )
            assert rows.keys() == COLOR_FIELDS.keys()
            tokens = {
                mode: {key: rows[label][index] for label, key in COLOR_FIELDS.items()}
                for index, mode in enumerate(("light", "dark"))
            }
            lines = re.search(r"```text\n(.*?)```", text, re.DOTALL)[1].splitlines()
            assert len(lines) == 6
            css = re.search(r"```css\n(.*?)```", text, re.DOTALL)[1]
            textures = {
                area: {
                    "blur": 0,
                    "light": light,
                    "shadow": shadow,
                    "edge": edge,
                    "paper": True,
                }
                for area, light, shadow, edge in (
                    ("canvas", 0, 0, "off"),
                    ("sidebar", 0, 1, "fine"),
                    ("bubbles", 0, 2, "fine"),
                    ("composer", 0, 7, "fine"),
                    ("cards", 5, 4, "fine"),
                )
            }
            await host.configure(
                CUSTOM_THEME,
                {
                    "palettes": {
                        PALETTE: {
                            "extends": "hearth",
                            "tokens": {**tokens, "shared": {"--radius-md": "16px"}},
                            "thinking": {"preset": "cat", "lines": lines},
                            "textures": textures,
                            "custom_css": css,
                        }
                    }
                },
                [],
            )
            (customized,) = host.themes()[0]["palettes"]
            assert customized["extends"] == "hearth"
            assert customized["contrast_warnings"] == []
            assert customized["thinking"]["lines"] == lines
            assert (
                "border-radius: 18px 18px 6px 18px;" in customized["custom_css"]["css"]
            )
            assert "linear-gradient" in customized["custom_css"]["css"]
            assert customized["custom_css"]["assets"] == []

            await host.configure(CUSTOM_THEME, {"palettes": {}}, [])
            assert host.themes()[0]["palettes"] == [default]
        finally:
            await host.close()

    asyncio.run(scenario())
