"""Build reproducible plugin archives and their host-readable registry."""

import argparse
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ROOT = REPO_ROOT
PACKAGES = ROOT / "plugins"
DIST = ROOT / "dist"
EXCLUDED_PARTS = frozenset({"__pycache__", "ui_src", "node_modules"})


@lru_cache(maxsize=1)
def _git_executable_paths() -> frozenset[str]:
    if os.name != "nt":
        return frozenset()
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-s", "--", "plugins"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
    except OSError:
        return frozenset()
    result = set()
    for line in out.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0].startswith("100755 "):
            rel = parts[1]
            result.add(rel.removeprefix("plugins/"))
    return frozenset(result)


def _is_executable(package: Path, relative: Path, source: Path) -> bool:
    if os.name == "nt":
        return f"{package.name}/{relative.as_posix()}" in _git_executable_paths()
    return bool(source.stat().st_mode & 0o111)


def build_archive(package: Path) -> bytes:
    data = io.BytesIO()
    with gzip.GzipFile(fileobj=data, mode="wb", filename="", mtime=0) as zipped:
        with tarfile.open(
            fileobj=zipped, mode="w", format=tarfile.USTAR_FORMAT
        ) as archive:
            for source in sorted(
                package.rglob("*"), key=lambda p: p.relative_to(package).as_posix()
            ):
                relative = source.relative_to(package)
                if any(
                    part.startswith(".") or part in EXCLUDED_PARTS
                    for part in relative.parts
                ):
                    continue
                if source.is_symlink():
                    raise ValueError(f"插件包禁止软链 {source}")
                if not source.is_file():
                    continue
                content = source.read_bytes()
                info = tarfile.TarInfo(f"{package.name}/{relative.as_posix()}")
                info.mode = 0o755 if _is_executable(package, relative, source) else 0o644
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
    return data.getvalue()


def registry_entry(manifest: dict, sha256: str) -> dict:
    """Describe the archive without changing its legacy install metadata."""
    author = manifest.get("author")
    if isinstance(author, dict):
        author = author.get("name")
    plugin_id = manifest["id"]
    version = manifest["version"]
    entry = {
        "id": plugin_id,
        "name": manifest["name"],
        "description": manifest["description"],
        "author": author if isinstance(author, str) and author.strip() else "Browallia",
        "license": manifest["license"],
        "latest_version": version,
        "min_pa_version": manifest["min_pa_version"],
        "runtime_type": manifest["runtime"]["type"],
        "download_url": f"dist/{plugin_id}-{version}.tar.gz",
        "sha256": sha256,
    }
    # Display hints only; the host must still confirm the packaged manifest.
    for key in ("permissions", "capabilities"):
        if key in manifest:
            entry[key] = manifest[key]
    return entry


def _collect_outputs() -> tuple[dict[str, bytes], str]:
    archives: dict[str, bytes] = {}
    entries = []
    for package in sorted(
        PACKAGES.glob("*/plugin.json"), key=lambda p: p.parent.name
    ):
        manifest = json.loads(package.read_text(encoding="utf-8"))
        plugin_id = manifest["id"]
        version = manifest["version"]
        if package.parent.name != plugin_id:
            raise ValueError(f"插件目录与 ID 不符 {package.parent}")
        archive = build_archive(package.parent)
        filename = f"{plugin_id}-{version}.tar.gz"
        archives[filename] = archive
        entries.append(registry_entry(manifest, hashlib.sha256(archive).hexdigest()))
    registry_text = (
        json.dumps(
            {"registry_version": "1.0", "plugins": entries},
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    return archives, registry_text


def build() -> None:
    DIST.mkdir(exist_ok=True)
    archives, registry_text = _collect_outputs()
    new_archives = {}
    for filename, archive in archives.items():
        target = DIST / filename
        if target.is_symlink() or (target.exists() and target.read_bytes() != archive):
            raise ValueError(f"归档已发布，不可覆盖：dist/{filename}；请先提升插件版本")
        if not target.exists():
            new_archives[target] = archive
    for target, archive in new_archives.items():
        with target.open("xb") as output:
            output.write(archive)
    (ROOT / "registry.json").write_text(registry_text, encoding="utf-8", newline="\n")


def check() -> int:
    archives, registry_text = _collect_outputs()
    mismatches: list[str] = []
    for filename, archive in archives.items():
        target = DIST / filename
        if target.is_symlink() or not target.is_file() or target.read_bytes() != archive:
            mismatches.append(f"dist/{filename}")
    registry_path = ROOT / "registry.json"
    if not registry_path.is_file() or registry_path.read_text(encoding="utf-8") != registry_text:
        mismatches.append("registry.json")
    if mismatches:
        print(
            "打包产物或索引已过期，请重新运行 python3 scripts/build_registry.py："
            + ", ".join(mismatches),
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify dist/ archives and registry.json are up to date without writing.",
    )
    args = parser.parse_args(argv)
    if args.check:
        return check()
    build()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
