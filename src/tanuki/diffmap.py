"""Map a unified git diff to the head-side line ranges GitHub accepts comments on."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

Status = Literal["added", "modified", "renamed", "deleted", "binary"]


@dataclass
class DiffFile:
    path: str
    old_path: str | None
    status: Status
    hunks: list[tuple[int, int]] = field(default_factory=list)

    def hunk_index(self, line: int) -> int | None:
        """Index of the hunk whose head-side range contains line, if any."""
        for i, (start, end) in enumerate(self.hunks):
            if start <= line <= end:
                return i
        return None


def _unquote(path: str) -> str:
    return path[1:-1] if len(path) >= 2 and path[0] == path[-1] == '"' else path


def _side_path(text: str) -> str | None:
    """Path from a ---/+++ line, without its a/ or b/ prefix; None for /dev/null."""
    path = _unquote(text.split("\t")[0])
    if path == "/dev/null":
        return None
    return path[2:] if path[:2] in ("a/", "b/") else path


def _git_line_paths(rest: str) -> tuple[str, str]:
    """Old and new path from `a/X b/Y`, the part after 'diff --git '."""
    if rest.startswith("a/") and len(rest) % 2 == 1:
        half = (len(rest) - 5) // 2
        p = rest[2:2 + half]
        if rest == f"a/{p} b/{p}":
            return p, p
    a, sep, b = rest.rpartition(" b/")
    if sep:
        a = _unquote(a)
        return (a[2:] if a.startswith("a/") else a), _unquote(b)
    return rest, rest


@dataclass
class _Entry:
    old: str
    new: str
    status: Status = "modified"
    hunks: list[tuple[int, int]] = field(default_factory=list)

    def to_file(self) -> DiffFile:
        if self.status == "deleted":
            return DiffFile(self.old, None, "deleted", [])
        if self.status == "binary":
            return DiffFile(self.new, None, "binary", [])
        old_path = self.old if self.status == "renamed" else None
        return DiffFile(self.new, old_path, self.status, self.hunks)


def parse_diff(text: str) -> dict[str, DiffFile]:
    """Parse `git diff` output; keyed by new path (deleted files by old path)."""
    entries: list[_Entry] = []
    cur: _Entry | None = None
    old_left = new_left = 0
    for line in text.split("\n"):
        # A file header can never be hunk content, even in a miscounted hunk.
        if (old_left > 0 or new_left > 0) and not line.startswith("diff --git "):
            tag = line[:1]
            if tag == "-":
                old_left -= 1
            elif tag == "+":
                new_left -= 1
            elif tag != "\\":
                old_left -= 1
                new_left -= 1
            continue
        old_left = new_left = 0
        if line.startswith("diff --git "):
            cur = _Entry(*_git_line_paths(line[len("diff --git "):]))
            entries.append(cur)
        elif cur is None:
            continue
        elif line.startswith("new file mode"):
            cur.status = "added"
        elif line.startswith("deleted file mode"):
            cur.status = "deleted"
        elif line.startswith("rename from "):
            cur.old, cur.status = _unquote(line[len("rename from "):]), "renamed"
        elif line.startswith("rename to "):
            cur.new, cur.status = _unquote(line[len("rename to "):]), "renamed"
        elif line.startswith("Binary files ") or line == "GIT binary patch":
            cur.status = "binary"
        elif line.startswith("--- "):
            path = _side_path(line[4:])
            if path is None:
                cur.status = "added"
            else:
                cur.old = path
        elif line.startswith("+++ "):
            path = _side_path(line[4:])
            if path is None:
                cur.status = "deleted"
            else:
                cur.new = path
        elif m := _HUNK.match(line):
            old_left = int(m.group(1)) if m.group(1) is not None else 1
            new_left = int(m.group(3)) if m.group(3) is not None else 1
            start = int(m.group(2))
            if new_left > 0:
                cur.hunks.append((start, start + new_left - 1))
    files = {}
    for e in entries:
        f = e.to_file()
        files[f.path] = f
    return files
