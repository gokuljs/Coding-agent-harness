"""Protect staged, unstaged and concurrent edits across successive Local actions."""

from __future__ import annotations

import os
import subprocess
from difflib import SequenceMatcher
from pathlib import Path

from .microvm_patch import MAX_TEXT_DIFF_BYTES, MAX_TEXT_DIFF_LINES


def _git(root: Path, *args: str) -> bytes | None:
    # Only inspect trees, index entries and raw blobs. No diff drivers, checkout
    # filters, hooks or on-demand object downloads may run on behalf of a task.
    env = dict(PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(
            ["/usr/bin/git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "-c", "protocol.allow=never", *args],
            cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _blobs(root: Path, *, index: bool) -> dict[str, str]:
    listing = _git(root, "ls-files", "--stage", "-z", "--", ".") if index else (
        _git(root, "ls-tree", "-rz", "HEAD", "--", ".")
    )
    objects = {}
    for record in (listing or b"").split(b"\0"):
        if not record:
            continue
        fields, path = record.split(b"\t", 1)
        mode, item, value = fields.split()
        regular = mode in (b"100644", b"100755") and (value == b"0" if index else item == b"blob")
        objects[os.fsdecode(path)] = (item if index else value).decode("ascii") if regular else ""
    return objects


def _text(data: bytes) -> bool:
    if len(data) > MAX_TEXT_DIFF_BYTES or data.count(b"\n") > MAX_TEXT_DIFF_LINES or b"\0" in data:
        return False
    try:
        data.decode()
        return True
    except UnicodeError:
        return False


# Odd positions are lines, even positions are gaps. Protect gaps left by
# deletions so an insertion cannot silently restore text the user removed.
def _span(start: int, end: int) -> range:
    if start == end:
        return range(2 * start, 2 * start + 1)
    return range(2 * start + 1, 2 * end)


def _advance(old: bytes, new: bytes, protected: set[int], *, user: bool) -> tuple[set[int], bool]:
    left, right = old.splitlines(True), new.splitlines(True)
    updated = set()
    overlaps = False
    if len(left) == len(right):
        # Repeated rows can make a replacement look like an insertion in one
        # place and a deletion in another. Preserve both possible interpretations.
        changed = {2 * i + 1 for i, (a, b) in enumerate(zip(left, right, strict=True)) if a != b}
        overlaps = not protected.isdisjoint(changed)
        updated.update(protected)
        if user:
            updated.update(changed)
    for op, i, j, k, end in SequenceMatcher(None, left, right).get_opcodes():
        if op == "equal":
            updated.update(p + 2 * (k - i) for p in range(2 * i, 2 * j + 1) if p in protected)
        else:
            hit = not protected.isdisjoint(_span(i, j))
            overlaps |= hit
            if user or hit:
                updated.update(_span(k, end))
    return updated, overlaps


class TaskEdits:
    """Track edits by file. Only successful writebacks advance Cipher's baseline."""

    def __init__(self, root: Path):
        self.root = root
        self.head = _blobs(root, index=False)
        self.index = _blobs(root, index=True)
        self.known = self.head.keys() | self.index.keys()
        self._applied: dict[str, tuple[bytes, set[int] | None]] = {}

    def _protected(self, path: str, before: bytes) -> set[int] | None:
        if not _text(before):
            return None
        if path in self._applied:
            previous, protected = self._applied[path]
            if protected is None or previous == before:
                return protected
            # Changes since our last write belong to the user.
            return _advance(previous, before, protected, user=True)[0]

        # Compare to both HEAD and the index. A staged edit may be undone
        # in the worktree and still need protection. Missing data is uncertain.
        protected = set()
        for oid in {self.head.get(path), self.index.get(path)}:
            if not oid:
                return None
            size = _git(self.root, "cat-file", "-s", oid)
            if not size or int(size) > MAX_TEXT_DIFF_BYTES:
                return None
            data = _git(self.root, "cat-file", "blob", oid)
            if data is None or not _text(data):
                return None
            if data != before:
                protected.update(_advance(data, before, set(), user=True)[0])
        return protected

    def needs_review(self, path: str, before: bytes | None, after: bytes | None) -> bool:
        if after is None or not _text(after):
            return True
        if before is None:
            return path in self.known
        protected = self._protected(path, before)
        return protected is None or _advance(before, after, protected, user=False)[1]

    def applied(self, path: str, before: bytes | None, after: bytes | None) -> None:
        self.known.add(path)
        if after is None:
            self._applied.pop(path, None)
            return
        protected = self._protected(path, before) if before is not None else set()
        if not _text(after):
            protected = None
        elif before is not None and protected is not None:
            protected, _ = _advance(before, after, protected, user=False)
        self._applied[path] = after, protected
