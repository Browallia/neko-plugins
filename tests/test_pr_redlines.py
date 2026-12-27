import ast
import importlib.util
import json
import subprocess

import pytest
from conftest import REPO

spec = importlib.util.spec_from_file_location(
    "check_pr_redlines", REPO / "scripts/check_pr_redlines.py"
)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("import contextvars\ncontextvars.Context().run(publish)", 2),
        ("import contextvars as cv\ncv.Context()", 2),
        ("from contextvars import Context as Empty\nEmpty()", 2),
        (
            "def publish():\n    from contextvars import Context\n    return Context()",
            3,
        ),
        ("import contextvars as cv\nmake = cv.Context\nmake()", 3),
        ("import contextvars\ncv = contextvars\ncv.Context().run(cv.copy_context)", 3),
    ],
)
def test_rejects_empty_event_context(source, line):
    assert guard.empty_context_calls(ast.parse(source)) == [line]


@pytest.mark.parametrize(
    "source",
    [
        "import contextvars\ncontextvars.copy_context().run(publish)",
        "from contextvars import copy_context as copy\ncopy().run(publish)",
        "from contextvars import Context\nassert isinstance(value, Context)",
        "from contextvars import ContextVar\nContextVar('plugin_state')",
        "from .contextvars import Context\nContext()",
        "from decimal import Context\nContext()",
        "from contextvars import Context\ndef plugin(Context):\n    Context()",
        "import contextvars\ncontextvars = Application()\ncontextvars.Context()",
    ],
)
def test_allows_context_preserving_and_unrelated_calls(source):
    assert guard.empty_context_calls(ast.parse(source)) == []


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(root, message):
    git(root, "add", "-A")
    git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        message,
    )


LATEST = "dist/example-plugin-2.0.0.tar.gz"
HISTORICAL = "dist/example-plugin-1.0.0.tar.gz"
INTERMEDIATE = "dist/example-plugin-1.5.0.tar.gz"


@pytest.fixture
def release_repo(tmp_path):
    root = tmp_path
    git(root, "init", "-b", "main")
    (root / "dist").mkdir()
    (root / HISTORICAL).write_bytes(b"published")
    (root / "registry.json").write_text('{"plugins": []}')
    commit(root, "Base release")
    git(root, "switch", "-c", "pr")
    manifest = root / "plugins/example-plugin/plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"id": "example-plugin", "version": "2.0.0"}')
    (root / LATEST).write_bytes(b"latest")
    (root / "registry.json").write_text(
        json.dumps(
            {
                "plugins": [
                    {
                        "id": "example-plugin",
                        "latest_version": "2.0.0",
                        "download_url": LATEST,
                    }
                ]
            }
        )
    )
    return root


def test_allows_current_archive_and_ignores_other_paths(release_repo):
    (release_repo / "dist/nested").mkdir()
    (release_repo / "dist/nested/other.tar.gz").write_bytes(b"outside scope")
    (release_repo / "dist/metadata.json").write_text("{}")
    commit(release_repo, "Current release")

    # Simulate a locally checked-out PR whose base branch has since advanced.
    git(release_repo, "switch", "main")
    (release_repo / "dist/other-plugin-1.0.0.tar.gz").write_bytes(b"other release")
    commit(release_repo, "Another release on main")
    git(release_repo, "switch", "pr")
    assert guard.archive_violations(release_repo, "main") == []


def test_checks_pr_merge_commit_from_shallow_checkout(release_repo, tmp_path_factory):
    (release_repo / INTERMEDIATE).write_bytes(b"unreleased")
    commit(release_repo, "Includes intermediate archive")
    git(release_repo, "switch", "main")
    (release_repo / "dist/other-plugin-1.0.0.tar.gz").write_bytes(b"other release")
    commit(release_repo, "Another release on main")
    base = git(release_repo, "rev-parse", "HEAD")
    git(
        release_repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "merge",
        "--no-ff",
        "--no-edit",
        "pr",
    )
    checkout = tmp_path_factory.mktemp("shallow-merge")
    git(checkout, "clone", "--depth", "2", release_repo.as_uri(), ".")
    assert git(checkout, "rev-parse", "--is-shallow-repository") == "true"
    (violation,) = guard.archive_violations(checkout, base)
    assert violation.startswith(f"{INTERMEDIATE}:")


def test_rejects_intermediate_and_unregistered_archives(release_repo):
    unexpected = "dist/other-plugin-2.0.0.tar.gz"
    for path in (INTERMEDIATE, unexpected):
        (release_repo / path).write_bytes(b"unreleased")
    commit(release_repo, "Too many archives")
    violations = guard.archive_violations(release_repo, "main")
    assert [message.split(":")[0] for message in violations] == [
        INTERMEDIATE,
        unexpected,
    ]


@pytest.mark.parametrize("change", ["modify", "delete", "rename", "mode", "symlink"])
def test_rejects_changes_to_published_archives(release_repo, change):
    archive = release_repo / HISTORICAL
    if change == "modify":
        archive.write_bytes(b"replacement")
    elif change == "mode":
        archive.chmod(0o755)
    elif change == "rename":
        archive.rename(release_repo / INTERMEDIATE)
    else:
        archive.unlink()
        if change == "symlink":
            archive.symlink_to((release_repo / LATEST).name)
    commit(release_repo, "Changed published archive")
    violations = guard.archive_violations(release_repo, "main")
    assert f"{HISTORICAL}: 已发布归档不可修改或删除" in violations


@pytest.mark.parametrize(
    "manifest",
    [
        None,
        '{"id": "example-plugin", "version": "2.1.0"}',
        '{"id": "different-plugin", "version": "2.0.0"}',
    ],
)
def test_rejects_archive_without_matching_manifest(release_repo, manifest):
    path = release_repo / "plugins/example-plugin/plugin.json"
    if manifest is None:
        path.unlink()
    else:
        path.write_text(manifest)
    commit(release_repo, "Registry disagrees with manifest")
    (violation,) = guard.archive_violations(release_repo, "main")
    assert violation.startswith(f"{LATEST}:")


def test_pr_base_from_environment_or_argument(release_repo, monkeypatch, capsys):
    (release_repo / INTERMEDIATE).write_bytes(b"unreleased")
    commit(release_repo, "Includes intermediate archive")
    base = git(release_repo, "rev-parse", "main")
    git(release_repo, "update-ref", "refs/remotes/origin/main", base)
    git(release_repo, "branch", "-D", "main")
    monkeypatch.setattr(guard, "ROOT", release_repo)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    assert guard.main([]) == 0
    monkeypatch.setenv("GITHUB_BASE_REF", "main")
    assert guard.main([]) == 1
    assert INTERMEDIATE in capsys.readouterr().err
    assert guard.main(["--base-ref", base]) == 1
    assert INTERMEDIATE in capsys.readouterr().err
    assert guard.main(["--base-ref", "missing"]) == 1
    assert "无法比较归档基线" in capsys.readouterr().err
