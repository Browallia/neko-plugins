"""Intersection of the segment globs used by the worktree boundary check."""

import re
from fnmatch import fnmatchcase
from itertools import combinations

from .git_workspace import matches, require

_TOKEN = re.compile(r"\[!?\]?[^\]]*\]|.", re.DOTALL)


def _intersect(left, right, star, compatible):
    # Walk pairs of offsets. A star may advance without input or stay in
    # place while its peer consumes one token. Never expand ** into paths.
    todo = [(0, 0)]
    seen = set()
    while todo:
        i, j = todo.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(left) and j == len(right):
            return True
        a = left[i] if i < len(left) else None
        b = right[j] if j < len(right) else None
        if a == star:
            todo.append((i + 1, j))
        if b == star:
            todo.append((i, j + 1))
        if a and b and (a == star or b == star or compatible(a, b)):
            todo.append((i + (a != star), j + (b != star)))
    return False


def _characters(a, b):
    if len(a) == 1 and a != "?":
        return fnmatchcase(a, b)
    if len(b) == 1 and b != "?":
        return fnmatchcase(b, a)
    # Character class membership can change only at a literal/range boundary.
    points = {1, ord("/") + 1}
    for char in a + b:
        points.update((ord(char), ord(char) + 1))
    return any(
        fnmatchcase(chr(point), a) and fnmatchcase(chr(point), b)
        for point in points
        if point != ord("/") and point <= 0x10FFFF
    )


def _segments(a, b):
    return _intersect(_TOKEN.findall(a), _TOKEN.findall(b), "*", _characters)


def overlap(a, b):
    if not any(c in a for c in "*?["):
        return matches(a, b)
    if not any(c in b for c in "*?["):
        return matches(b, a)
    return _intersect(a.split("/"), b.split("/"), "**", _segments)


def check_writers(slots, default_repo=None):
    writers = [
        s for s in slots if not s["read_only"] and s["stage"] in ("running", "waiting")
    ]
    require(len(writers) <= 4, "并发写槽位不能超过四个", 409)
    for first, second in combinations(writers, 2):
        if (first.get("repo_path") or default_repo) != (
            second.get("repo_path") or default_repo
        ):
            continue
        # An empty allowlist imposes no restriction in git_workspace.violations.
        conflict = any(
            overlap(a, b)
            for a in first["touches"] or ["**"]
            for b in second["touches"] or ["**"]
        )
        require(
            not conflict,
            f"槽位 {first['slot_id']} 与 {second['slot_id']} 的写入范围重叠",
            409,
        )
