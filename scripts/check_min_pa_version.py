"""Verify every plugin manifest loads cleanly under its declared `min_pa_version` host release."""

from __future__ import annotations

import argparse
import inspect
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from collections import defaultdict
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parents[1]
PLUGINS_DIR = ROOT / "plugins"


def _extract_archive(tar: tarfile.TarFile, dest: Path) -> None:
    if "filter" in inspect.signature(tar.extractall).parameters:
        tar.extractall(dest, filter="data")
        return

    # Python 3.11.0–3.11.3: validate the whole archive before writing to the fresh directory.
    for member in tar.getmembers():
        path = PureWindowsPath(member.name)  # Recognizes both slash styles and drive prefixes.
        if path.anchor or ".." in path.parts or not (member.isfile() or member.isdir()):
            raise ValueError(f"Unsafe host archive member: {member.name!r}")
    tar.extractall(dest)


def _extract_host_tag(host_repo: Path, tag: str, dest: Path) -> None:
    archive_bytes = subprocess.run(
        ["git", "-C", str(host_repo), "archive", "--format=tar", tag, "backend"],
        check=True,
        capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as tar:
        _extract_archive(tar, dest)


def verify_all(host_repo: Path) -> int:
    by_version: dict[str, list[Path]] = defaultdict(list)
    for manifest_path in sorted(PLUGINS_DIR.glob("*/plugin.json")):
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        min_ver = str(data.get("min_pa_version") or "").strip()
        if not min_ver:
            print(f"{manifest_path}: 缺少 min_pa_version", file=sys.stderr)
            return 1
        by_version[min_ver].append(manifest_path.parent)

    failures: list[str] = []
    for min_ver, packages in sorted(by_version.items()):
        tag = f"v{min_ver}"
        ref_check = subprocess.run(
            ["git", "-C", str(host_repo), "rev-parse", "--verify", f"refs/tags/{tag}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if ref_check.returncode != 0:
            failures.append(f"宿主仓库 {host_repo} 缺少发布标签 {tag}")
            continue
        with tempfile.TemporaryDirectory(prefix=f"neko-host-{min_ver}-") as tmp:
            tmp_path = Path(tmp)
            _extract_host_tag(host_repo, tag, tmp_path)
            code = (
                "import sys\n"
                "from pathlib import Path\n"
                "from backend.plugins.manifest import load_manifest\n"
                "for raw in sys.argv[1:]:\n"
                "    load_manifest(Path(raw))\n"
            )
            env = {**os.environ, "PYTHONPATH": str(tmp_path)}
            for pkg in packages:
                proc = subprocess.run(
                    [sys.executable, "-c", code, str(pkg)],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout).strip().splitlines()
                    last = detail[-1] if detail else "load_manifest failed"
                    failures.append(
                        f"{pkg.name} 声明 min_pa_version={min_ver}，但在 {tag} 下加载失败：{last}"
                    )
                else:
                    print(f"OK {pkg.name} -> {tag}")

    if failures:
        for item in failures:
            print(f"min_pa_version check failed: {item}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--host-repo",
        default=os.environ.get("PA_HOST", ""),
        help="Path to Browallia/neko-agent git checkout containing release tags.",
    )
    args = parser.parse_args(argv)
    if not args.host_repo:
        parser.error("请设置 PA_HOST 或传入 --host-repo")
    return verify_all(Path(args.host_repo).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
