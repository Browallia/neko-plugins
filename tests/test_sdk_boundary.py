"""Official plugin sources depend only on the public host SDK and managed HTTP."""

import ast

import pytest
from conftest import REPO

# Dynamic imports aren't needed by official plugins. Reject nonliteral module
# names too, since an AST check cannot prove what they resolve to at runtime.
DYNAMIC_IMPORTS = {
    "__import__",
    "builtins.__import__",
    "importlib.__import__",
    "importlib.import_module",
    "importlib.util.find_spec",
}
DIRECT_PORTS = {"subprocess", "httpx", "http.client", "urllib.request", "aiohttp", "requests"}
DIRECT_CALLS = {
    "socket.create_connection",
    "asyncio.create_subprocess_exec",
    "asyncio.create_subprocess_shell",
    "asyncio.subprocess.create_subprocess_shell",
    "asyncio.subprocess.create_subprocess_exec",
}


def boundary_violations(tree):
    nodes = list(ast.walk(tree))  # Includes function-local and conditional imports.
    aliases = {}
    violations = []

    def banned(module):
        return any(
            module == root or module.startswith(root + ".")
            for root in DIRECT_PORTS | {"backend"}
        )

    for node in nodes:
        if isinstance(node, ast.Import):
            for item in node.names:
                name = item.name
                if item.asname:
                    aliases[item.asname] = name
                if banned(name):
                    violations.append((node.lineno, name))
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            for item in node.names:
                name = f"{node.module}.{item.name}"
                aliases[item.asname or item.name] = name
                if banned(name) or name in DIRECT_CALLS:
                    violations.append((node.lineno, name))
                    break

    def qualified_name(node):
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{qualified_name(node.value)}.{node.attr}"
        return ""

    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            name = qualified_name(node.value)
            if name in DYNAMIC_IMPORTS | DIRECT_CALLS:
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    if isinstance(target, ast.Name):
                        aliases[target.id] = name

    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        func = qualified_name(node.func)
        if func in DIRECT_CALLS:
            violations.append((node.lineno, func))
        if func in DYNAMIC_IMPORTS:
            target = (
                node.args[0]
                if node.args
                else next((kw.value for kw in node.keywords if kw.arg == "name"), None)
            )
            if not isinstance(target, ast.Constant) or not isinstance(
                target.value, str
            ):
                violations.append((node.lineno, f"{func}: nonliteral module name"))
            elif banned(target.value):
                violations.append((node.lineno, target.value))
    return sorted(set(violations))


def test_official_plugins_use_only_public_sdk_and_managed_http():
    sources = sorted((REPO / "plugins").rglob("*.py"))
    assert sources
    violations = []
    for path in sources:
        tree = ast.parse(path.read_bytes(), filename=str(path))
        violations.extend(
            f"{path.relative_to(REPO)}:{line}: {name}"
            for line, name in boundary_violations(tree)
        )
    assert not violations, "Use neko_plugin_sdk and host-managed ports:\n" + "\n".join(
        violations
    )


@pytest.mark.parametrize(
    "source",
    [
        "import backend.runtime",
        "from backend.plugins.sdk import PluginBase",
        "def f():\n    from backend import runtime",
        "def f():\n    __import__('backend.runtime')",
        "import importlib as il\nil.import_module('backend.plugins.sdk')",
        "from importlib import import_module as load\nload(name='backend.core')",
        "from builtins import __import__ as load\nload('backend')",
        "import importlib\nload = importlib.import_module\nload('backend.core')",
        "import importlib\nimportlib.import_module(module_name)",
        "from importlib.util import find_spec\nfind_spec('backend.core')",
        "import httpx as http",
        "from urllib import request",
        "import socket as s\ns.create_connection(('localhost', 80))",
        "from asyncio import create_subprocess_exec as run",
        "from asyncio import create_subprocess_shell",
        "import subprocess as child",
        "from subprocess import check_output as inspect",
    ],
)
def test_boundary_detects_import_and_call_forms(source):
    assert boundary_violations(ast.parse(source))


def test_boundary_allows_public_sdk_and_relative_imports():
    assert not boundary_violations(
        ast.parse("""
from neko_plugin_sdk import PluginBase
from . import backend
from .backend import helper
import importlib
importlib.import_module('neko_plugin_sdk')
""")
    )
