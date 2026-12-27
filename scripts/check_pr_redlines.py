"""Check plugin event contexts and preserve published release archives."""

import argparse
import ast
import json
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EMPTY_CONTEXT = "contextvars.Context"


def empty_context_calls(tree: ast.AST) -> list[int]:
    # Resolve explicit imports and simple aliases conservatively. If a name
    # also has an unrelated binding, a file-wide scan cannot attribute the call.
    nodes = list(ast.walk(tree))
    assignments = {}
    bindings = defaultdict(list)
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            assignments.update(
                (target, node.value)
                for target in targets
                if isinstance(target, ast.Name) and node.value is not None
            )

    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                bindings[alias.asname or root].append(
                    alias.name if alias.asname else root
                )
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                qualified = f"{node.module}.{alias.name}" if not node.level else None
                bindings[alias.asname or alias.name].append(qualified)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bindings[node.id].append(assignments.get(node))
        elif isinstance(node, ast.arg):
            bindings[node.arg].append(None)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings[node.name].append(None)
        elif (
            isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar))
            and node.name
        ):
            bindings[node.name].append(None)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bindings[node.rest].append(None)

    def resolve(value, seen=frozenset()):
        if isinstance(value, ast.Attribute):
            parent = resolve(value.value, seen)
            return f"{parent}.{value.attr}" if parent else None
        if isinstance(value, ast.Name):
            if value.id in seen:
                return None
            names = {
                resolve(candidate, seen | {value.id})
                for candidate in bindings[value.id]
            }
            if len(names) == 1:
                return names.pop()
            return None
        return value if isinstance(value, str) else None

    # copy_context() preserves the active causal chain. Creating an empty
    # Context, even to copy it later, discards that chain.
    return sorted(
        node.lineno
        for node in nodes
        if isinstance(node, ast.Call) and resolve(node.func) == EMPTY_CONTEXT
    )


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True
    ).stdout


def archive_violations(root: Path, base_ref: str) -> list[str]:
    try:
        base = _git(
            root, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"
        )
    except subprocess.CalledProcessError:
        base = _git(
            root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"refs/remotes/origin/{base_ref}^{{commit}}",
        )
    changes = _git(
        root,
        "diff",
        "--merge-base",
        "--no-renames",
        "--name-status",
        "-z",
        base.decode().strip(),
        "HEAD",
        "--",
        ":(top,glob)dist/*.tar.gz",
    ).split(b"\0")[:-1]
    registry = json.loads((root / "registry.json").read_text(encoding="utf-8"))
    latest = {
        path: entry
        for entry in registry["plugins"]
        if (path := f"dist/{entry['id']}-{entry['latest_version']}.tar.gz")
        == entry["download_url"]
    }
    violations = []
    for status, raw_path in zip(changes[::2], changes[1::2], strict=True):
        path = os.fsdecode(raw_path)
        if status != b"A":
            violations.append(f"{path}: 已发布归档不可修改或删除")
            continue
        entry = latest.get(path)
        if entry and _matches_manifest(root, entry):
            continue
        violations.append(
            f"{path}: 新增归档必须对应 registry.json 和 plugin.json 中的当前发布版本"
        )
    return violations


def _matches_manifest(root: Path, entry: dict) -> bool:
    plugin = root / "plugins" / entry["id"]
    if plugin.parent != root / "plugins":
        return False
    try:
        manifest = json.loads((plugin / "plugin.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    return (
        manifest["id"] == entry["id"] and manifest["version"] == entry["latest_version"]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-ref",
        default=os.environ.get("GITHUB_BASE_REF"),
        help="Compare committed archives at HEAD with this ref's merge base.",
    )
    args = parser.parse_args(argv)
    violations = []
    for path in sorted((ROOT / "plugins").rglob("*.py")):
        tree = ast.parse(path.read_bytes(), filename=str(path.relative_to(ROOT)))
        violations.extend(
            f"{path.relative_to(ROOT)}:{line}: 禁止用 {EMPTY_CONTEXT}() 创建空上下文"
            for line in empty_context_calls(tree)
        )
    if args.base_ref:
        try:
            violations.extend(archive_violations(ROOT, args.base_ref))
        except subprocess.CalledProcessError as error:
            reason = os.fsdecode(error.stderr).strip()
            violations.append(f"无法比较归档基线 {args.base_ref!r}：{reason}")
    if violations:
        print("\n".join(violations), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
