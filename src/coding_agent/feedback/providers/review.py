"""Read-only review against the initial local tree or uploaded guest mirror."""

import asyncio
import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ...microvm_workspace import MAX_WORKSPACE_BYTES, exportable, path_parts
from ..changes import snapshot
from ..state import Check, CheckResult, Finding
from . import _source


@dataclass(frozen=True)
class _File:
    digest: bytes


def _inspect(root: Path, paths: Iterable[str]) -> dict[str, _File | None]:
    files = {}
    remaining = MAX_WORKSPACE_BYTES
    for path in paths:
        try:
            if remaining <= 0 or not exportable(path_parts(path)):
                files[path] = None
                continue
            source = _source(root, path).encode()
            remaining -= len(source)
            files[path] = _File(hashlib.sha256(source).digest())
        except (OSError, ValueError):
            files[path] = None
    return files


class ReviewProvider:
    """Review only observed mutations. Never reset or amend a user's files."""

    def __init__(self, root: Path):
        self.root = root
        self.begin_turn()

    def begin_turn(self) -> None:
        self.original: dict[str, _File | None] | None = None
        self.planned: set[str] = set()

    def checks(self, event: str, files: frozenset[str]) -> Iterable[Check]:
        if event == "before_mutation":
            self.planned.update(files)
            if self.original is None:
                yield Check("review", "initial", frozenset(), required=False)
        elif event in {"edit_batch_completed", "completion_requested"} and files:
            # A diff alone does not satisfy required behavioral verification.
            yield Check("review", "changes", files, required=False)

    async def run(self, check: Check) -> CheckResult:
        return await asyncio.to_thread(self._review, check)

    def _review(self, check: Check) -> CheckResult:
        current = snapshot(self.root)
        if check.definition == "initial":
            self.original = _inspect(self.root, sorted(current))
            return CheckResult("passed")
        if self.original is None:
            return CheckResult("unknown", summary="No trusted starting snapshot for review.")

        latest = _inspect(self.root, sorted(check.files.intersection(current)))
        changes = []
        findings = []
        for path in sorted(check.files):
            if not exportable(path_parts(path)):
                findings.append(Finding("", "Sensitive path changed. Inspect locally.", "private-change",
                                        severity="warning"))
                continue
            if path in self.original and path in latest and latest[path] and self.original[path] == latest[path]:
                continue
            if path not in latest and path not in self.original:
                continue
            change = "deleted" if path not in latest else "modified" if path in self.original else "added"
            changes.append(f"{change} {path}")
            if path not in self.planned:
                findings.append(Finding(path, "Confirm this shell change matches the task.", "unplanned-change",
                                        severity="warning"))
            if (path in latest and latest[path] is None) or (path in self.original and self.original[path] is None):
                findings.append(Finding(path, "Content unavailable for review.", "unreadable", severity="warning"))
        summary = ", ".join(changes)[:1000] or ("Review restricted." if findings else "No net changes.")
        return CheckResult("passed", tuple(findings), summary)
