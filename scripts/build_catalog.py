"""Generate the bilingual Neko Bazaar catalog from published plugin metadata."""

import argparse
import hashlib
import json
import os
import re
import sys
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

from build_registry import registry_entry

ROOT = Path(__file__).resolve().parents[1]
REPO = "Browallia/neko-plugins"
SOURCE = f"https://github.com/{REPO}"
RAW = f"https://raw.githubusercontent.com/{REPO}/main"
LOCALES = ("zh-CN", "en")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?")
PERMISSIONS = {
    "secrets:own": (
        "读写插件专属凭证库。",
        "Reads and writes the plugin's own credential vault.",
    ),
    "storage:own": (
        "读写插件专属数据目录。",
        "Reads and writes the plugin's own data directory.",
    ),
    "host:info": (
        "读取宿主绑定地址、端口和访问令牌强度信息。",
        "Reads the host bind address, port, and access token strength information.",
    ),
    "http:webhook": (
        "接收插件 Webhook 请求。",
        "Receives requests at plugin webhook endpoints.",
    ),
    "network:outbound:*": (
        "通过宿主管控 HTTP 接口访问任意公网 HTTPS 主机。",
        "Allows HTTPS requests to any public host through the managed HTTP interface.",
    ),
    "network:outbound:": (
        "通过宿主管控 HTTP 接口访问指定公网 HTTPS 主机 {scope}。",
        "Allows managed HTTPS requests to the specified public host {scope}.",
    ),
    "network:private": (
        "通过宿主管控 HTTP 接口访问私网 HTTPS 服务。",
        "Allows HTTPS requests to private-network services through the managed HTTP interface.",
    ),
    "network:loopback": (
        "通过宿主管控 HTTP 接口访问本机回环 HTTP / HTTPS 服务。",
        "Allows HTTP and HTTPS requests to loopback services through the managed HTTP interface.",
    ),
    "events:subscribe:": (
        "订阅匹配 {scope} 的宿主事件。",
        "Subscribes to host events matching {scope}.",
    ),
    "events:publish:": (
        "向已订阅的插件发布 {scope} 事件。",
        "Publishes {scope} events to subscribed plugins.",
    ),
    "process:spawn:": (
        "由宿主管理启动 {scope} 进程。",
        "Starts {scope} under host process supervision.",
    ),
    "runtime:provider": (
        "向宿主注册运行时提供方。",
        "Registers runtime providers with the host.",
    ),
    "runtime:codex_profile": (
        "使用宿主管理的独立 Codex 配置。",
        "Uses host-managed isolated Codex profiles.",
    ),
    "runtime:invoke": (
        "调用宿主管理的模型运行时。",
        "Invokes the host-managed model runtime.",
    ),
    "runtime:owner": (
        "在插件的独立会话中运行和查询任务。",
        "Runs and lists tasks in the plugin's isolated sessions.",
    ),
    "runtime:repository": (
        "查看本地 Git 仓库的分支、提交和修改状态。",
        "Reads branches, commits, and change status in local Git repositories.",
    ),
    "runtime:codex_history": (
        "只读查看用户指定的本机 Codex 会话历史。",
        "Reads local Codex history for sessions specified by the user.",
    ),
    "continuation:signal": (
        "向主会话报告已授权等待事项的结果，或撤回等待。",
        "Reports results of authorized waits to the main session or withdraws them.",
    ),
    "attention:publish": ("向宿主发布提醒。", "Publishes attention items to the host."),
}


def permission_summaries(permissions: list[str], locale: str) -> list[str]:
    if not isinstance(permissions, list):
        raise ValueError("官方目录需要可逐项翻译的权限列表")
    summaries = []
    for code in permissions:
        if not isinstance(code, str):
            raise ValueError(f"无效的权限声明：{code!r}")
        prefix, _, scope = code.rpartition(":")
        text = PERMISSIONS.get(code) or (
            PERMISSIONS.get(f"{prefix}:") if scope else None
        )
        if not text or code.endswith(":"):
            raise ValueError(f"缺少双语权限说明：{code}")
        summaries.append(f"{code} — {text[LOCALES.index(locale)].format(scope=scope)}")
    return summaries


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _doc_url(package: Path, page: str) -> str:
    target = (package / page).resolve()
    if (
        not target.is_relative_to(package.resolve())
        or not target.is_file()
        or target.suffix != ".md"
    ):
        raise ValueError(f"无效的文档链接：{package.name}/{page}")
    return f"{SOURCE}/blob/main/{quote(target.relative_to(ROOT.resolve()).as_posix())}"


def collect_plugins() -> list[dict]:
    metadata = _load(ROOT / "scripts/catalog_metadata.json")
    registry = _load(ROOT / "registry.json")
    indexed = {item["id"]: item for item in registry["plugins"]}
    manifests = {
        path.parent.name: path for path in (ROOT / "plugins").glob("*/plugin.json")
    }
    if (
        registry["registry_version"] != "1.0"
        or len(indexed) != len(registry["plugins"])
        or indexed.keys() != manifests.keys()
        or manifests.keys() != metadata["plugins"].keys()
    ):
        raise ValueError("registry.json、插件清单和双语目录的插件 ID 必须一致且唯一")

    plugins = []
    for plugin_id, path in sorted(manifests.items()):
        manifest = _load(path)
        entry = indexed[plugin_id]
        version = manifest["version"]
        if (
            manifest["id"] != plugin_id
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,47}", plugin_id)
            or not VERSION.fullmatch(version)
            or not VERSION.fullmatch(manifest["min_pa_version"])
        ):
            raise ValueError(f"无效的插件 ID 或版本：{plugin_id}")
        archive = ROOT / f"dist/{plugin_id}-{version}.tar.gz"
        if archive.is_symlink():
            raise ValueError(f"归档禁止软链：{archive.name}")
        with archive.open("rb") as stream:
            sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        expected = registry_entry(manifest, sha256)
        if any(entry.get(key) != value for key, value in expected.items()):
            raise ValueError(f"registry.json 与插件清单或归档不一致：{plugin_id}")

        copy = metadata["plugins"][plugin_id]
        category = copy["category"]
        docs = manifest.get("docs")
        page = (
            copy.get("docs_page")
            or (docs.get("entry") if isinstance(docs, dict) else None)
            or "README.md"
        )
        shared = {
            "category": category,
            "docs_url": _doc_url(path.parent, page),
            "readme_url": _doc_url(path.parent, "README.md"),
            "source_url": f"{SOURCE}/tree/main/plugins/{quote(plugin_id)}",
            "author": entry["author"],
            "official": True,
            "version": entry["latest_version"],
            "min_pa_version": entry["min_pa_version"],
            "sha256": entry["sha256"],
            "download_url": f"{RAW}/{quote(entry['download_url'])}",
        }
        i18n = {}
        for locale in LOCALES:
            fields = {
                "name": copy[locale]["name"],
                "summary": copy[locale]["summary"],
                "category_label": metadata["categories"][category][locale],
            }
            if not all(
                isinstance(value, str) and value.strip() for value in fields.values()
            ):
                raise ValueError(f"双语文案缺失：{plugin_id}/{locale}")
            i18n[locale] = {
                **fields,
                **shared,
                "permissions_summary": permission_summaries(
                    manifest["permissions"], locale
                ),
            }
        plugins.append({"id": plugin_id, **i18n[LOCALES[0]], "i18n": i18n})
    return plugins


def _github_items(endpoint: str, token: str | None):
    page = 1
    while True:
        request = Request(
            f"https://api.github.com/{endpoint}?per_page=100&page={page}",
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        if token:
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        with urlopen(request, timeout=5) as response:
            items = json.load(response)
        if not isinstance(items, list) or not all(
            isinstance(item, dict) for item in items
        ):
            raise ValueError("Unexpected GitHub list response")
        yield from items
        if len(items) < 100:
            return
        page += 1


def _valid_count(value) -> bool:
    return type(value) is int and value >= 0


def release_downloads(
    repo: str, token: str | None, plugins: list[dict]
) -> dict[str, int]:
    # Count only published dist filenames, including past versions. Git blob downloads
    # are not observable in the Releases API and are never counted here.
    plugin_ids = sorted((plugin["id"] for plugin in plugins), key=len, reverse=True)
    archives = {}
    for archive in (ROOT / "dist").glob("*.tar.gz"):
        stem = archive.name.removesuffix(".tar.gz")
        for plugin_id in plugin_ids:
            prefix = f"{plugin_id}-"
            if stem.startswith(prefix) and VERSION.fullmatch(stem.removeprefix(prefix)):
                archives[archive.name] = plugin_id
                break
    totals: dict[str, int] = {}
    try:
        for release in _github_items(f"repos/{repo}/releases", token):
            if release.get("draft"):
                continue
            release_id = release.get("id")
            if not _valid_count(release_id):
                raise ValueError("Missing GitHub release ID")
            for asset in _github_items(
                f"repos/{repo}/releases/{release_id}/assets", token
            ):
                plugin_id = archives.get(asset["name"])
                if plugin_id is None or asset.get("state") != "uploaded":
                    continue
                count = asset.get("download_count")
                if not _valid_count(count):
                    raise ValueError("Invalid GitHub asset download count")
                totals[plugin_id] = totals.get(plugin_id, 0) + count
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as error:
        # A partial traversal is not a valid aggregate, including on rate limits.
        # Don't log exception details: they may contain request or response data.
        print(
            f"catalog: warning: GitHub Releases API query failed ({type(error).__name__}); "
            "setting downloads to null",
            file=sys.stderr,
        )
        return {}
    return totals


def render(plugins: list[dict], downloads: dict[str, int]) -> str:
    for plugin in plugins:
        count = downloads.get(plugin["id"])
        plugin["downloads"] = count
        for fields in plugin["i18n"].values():
            fields["downloads"] = count
    data = {"catalog_version": "1.0", "default_locale": LOCALES[0], "plugins": plugins}
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate the snapshot offline without writing.",
    )
    parser.add_argument(
        "--github-repo", help="Fetch GitHub Release downloads for OWNER/REPO."
    )
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")
    repo = args.github_repo or (REPO if token else None)
    if repo and (
        not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", repo)
        or repo.split("/", 1)[1] in {".", ".."}
    ):
        parser.error("--github-repo must be OWNER/REPO")
    path = ROOT / "catalog.json"
    try:
        plugins = collect_plugins()
        if args.check:
            # Counts cannot be reproduced offline; validate their type and require
            # identical values in the default entry and both locales.
            downloads = {}
            for entry in _load(path)["plugins"]:
                count = entry["downloads"]
                if count is not None:
                    if not _valid_count(count):
                        raise ValueError(f"无效的下载量：{entry['id']}")
                    downloads[entry["id"]] = count
            if path.read_text(encoding="utf-8") != render(plugins, downloads):
                raise ValueError(
                    "catalog.json 已过期，请重新运行 python3 scripts/build_catalog.py"
                )
        else:
            downloads = release_downloads(repo, token, plugins) if repo else {}
            path.write_text(
                render(plugins, downloads), encoding="utf-8", newline="\n"
            )
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"catalog: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
