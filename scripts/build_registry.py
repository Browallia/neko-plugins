"""Build reproducible plugin archives and their host-readable registry."""

import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "plugins"
DIST = ROOT / "dist"


def build_archive(package):
    data = io.BytesIO()
    with gzip.GzipFile(fileobj=data, mode="wb", filename="", mtime=0) as zipped:
        with tarfile.open(
            fileobj=zipped, mode="w", format=tarfile.USTAR_FORMAT
        ) as archive:
            for source in sorted(package.rglob("*")):
                relative = source.relative_to(package)
                if any(
                    part.startswith(".") or part == "__pycache__"
                    for part in relative.parts
                ):
                    continue
                if source.is_symlink():
                    raise ValueError(f"插件包禁止软链 {source}")
                if not source.is_file():
                    continue
                content = source.read_bytes()
                info = tarfile.TarInfo(f"{package.name}/{relative.as_posix()}")
                info.mode = (
                    0o755
                    if relative.as_posix() == "desktop_app_server.mjs"
                    else 0o644
                )
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
    return data.getvalue()


def build():
    DIST.mkdir(exist_ok=True)
    entries = []
    for package in sorted(PACKAGES.glob("*/plugin.json")):
        manifest = json.loads(package.read_text())
        plugin_id = manifest["id"]
        version = manifest["version"]
        if package.parent.name != plugin_id:
            raise ValueError(f"插件目录与 ID 不符 {package.parent}")
        archive = build_archive(package.parent)
        filename = f"{plugin_id}-{version}.tar.gz"
        (DIST / filename).write_bytes(archive)
        entries.append(
            {
                "id": plugin_id,
                "name": manifest["name"],
                "description": manifest["description"],
                "author": manifest["author"]["name"],
                "license": manifest["license"],
                "latest_version": version,
                "min_pa_version": manifest["min_pa_version"],
                "runtime_type": manifest["runtime"]["type"],
                "download_url": f"dist/{filename}",
                "sha256": hashlib.sha256(archive).hexdigest(),
            }
        )
    (ROOT / "registry.json").write_text(
        json.dumps(
            {"registry_version": "1.0", "plugins": entries},
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    build()
