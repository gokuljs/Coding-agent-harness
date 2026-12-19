"""Read-only review against the initial local tree or uploaded guest mirror."""

import asyncio
import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ...microvm_workspace import MAX_WORKSPACE_BYTES, WorkspaceFile, decode_manifest, exportable, path_parts
from ..changes import snapshot
from ..state import Check, CheckResult, Finding, Run
from . import _source


_SECRET = re.compile(
    r"""(?i)\b(?:password|api[_-]?key|secret|access[_-]?token|token)["']?\s*[:=]\s*["'][^"']{6,}"""
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\b(?:sk-|ghp_)[a-zA-Z0-9_-]{16,}"
)
_DEBUG = re.compile(r"^\s*(?:debugger\b|(?:breakpoint|print|console\.(?:debug|log)|fmt\.Println|dbg!)\s*\()")
_TEST = re.compile(r"^\s*(?:(?:async )?def test\w*|func Test\w+|#\[test\]|(?:it|test)\s*\()")
_ASSERT = re.compile(r"\b(?:assert\w*|expect)\b")
_TRIVIAL = re.compile(r"^\s*(?:assert\s+True|assert!\(true\)|expect\(true\).toBe\(true\))\s*;?\s*$")


@dataclass(frozen=True)
class _File:
    digest: bytes
    tests: int
    assertions: int
    flagged: tuple[tuple[str, bytes, int], ...]


def _analyze(data: bytes) -> _File:
    tests = assertions = 0
    flagged = []
    for number, line in enumerate(data.decode().splitlines(), 1):
        tests += bool(_TEST.search(line))
        assertions += bool(_ASSERT.search(line) and not _TRIVIAL.match(line))
        for code, pattern in (("sensitive-value", _SECRET), ("debug-output", _DEBUG)):
            if pattern.search(line):
                flagged.append((code, hashlib.sha256(line.strip().encode()).digest(), number))
    return _File(hashlib.sha256(data).digest(), tests, assertions, tuple(flagged))


def _risks(path: str, before: _File | None, after: _File | None) -> Iterable[Finding]:
    if before and before.tests > (after.tests if after else 0):
        yield Finding(path, "Review removed tests.", "removed-test", severity="warning")
    if before and after and before.assertions > after.assertions:
        yield Finding(path, "An assertion was removed or weakened.", "weakened-assertion", severity="warning")
    if not after:
        return
    previous = Counter((code, digest) for code, digest, _ in before.flagged) if before else Counter()
    for code, digest, line in after.flagged:
        if previous[code, digest]:
            previous[code, digest] -= 1
            continue
        message = "Possible credential added. Value withheld." if code == "sensitive-value" else "Review debug output."
        yield Finding(path, message, code, line=line, severity="warning")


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
            files[path] = _analyze(source)
        except (OSError, ValueError):
            files[path] = None
    return files


def _inspect_upload(files: Sequence[WorkspaceFile]) -> dict[str, _File | None]:
    original = {}
    for path, entry in decode_manifest(files).items():
        # Match the mirror's regular-file and source-size limits without
        # materializing a second tree or following guest symlinks.
        if entry.kind != "file" or len(entry.data) > 2 * 1024 * 1024:
            original[path] = None
            continue
        try:
            original[path] = _analyze(entry.data)
        except UnicodeDecodeError:
            original[path] = None
    return original


class ReviewProvider:
    """Review only observed mutations. Never reset or amend a user's files."""

    def __init__(self, root: Path, *, original_upload: Callable[[], Sequence[WorkspaceFile]] | None = None):
        self.root = root
        self.original_upload = original_upload
        self.original: dict[str, _File | None] | None = None
        self.begin_turn()

    def begin_turn(self) -> None:
        if self.original_upload is None:
            self.original = None
        self.planned: set[str] = set()
        self._tools: dict[str, bytes] = {}
        self._failures: dict[str, list[bytes]] = {}

    def on_tool(self, name: str, outcome: str, content: str) -> str | None:
        if outcome != "failed":
            self._tools.pop(name, None)
            return None
        digest = hashlib.sha256(content.encode()).digest()
        previous = self._tools.get(name)
        self._tools[name] = digest
        if previous == digest:
            return "The same tool error repeated. Inspect its cause or try a different command."
        return None

    def on_result(self, run: Run, result: CheckResult) -> str | None:
        name = run.check.name
        if result.status != "failed":
            self._failures.pop(name, None)
            return None
        # Compare failures, not the file name or the number of edits. Do not
        # keep failure text or log output in the progress tracker.
        errors = sorted((f.path, f.code, f.symbol, f.message) for f in result.findings if f.severity == "error")
        digest = hashlib.sha256(repr(errors or result.summary).encode()).digest()
        recent = self._failures.get(name, [])
        self._failures[name] = [*recent[-1:], digest]
        if recent and recent[-1] == digest:
            return "The same failure persists. Inspect the failing input and try a different hypothesis."
        if len(recent) == 2 and recent[0] == digest:
            return "Two failures are alternating. Compare both revisions before editing again."
        return None

    def on_budget(self, remaining: int) -> str | None:
        if remaining <= 3 and (self._tools or self._failures):
            return f"Only {remaining} model calls remain. Prioritize one focused check or disclose the blocker."
        return None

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
        if check.definition == "initial":
            # Guest launch is lazy. Only read the upload once the first tool
            # has started the guest, and keep it across turns and /apply.
            if self.original_upload is not None:
                self.original = _inspect_upload(self.original_upload())
            else:
                self.original = _inspect(self.root, sorted(snapshot(self.root)))
            return CheckResult("passed")
        if self.original is None:
            return CheckResult("unknown", summary="No trusted starting snapshot for review.")

        latest = _inspect(self.root, sorted(check.files.intersection(snapshot(self.root))))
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
            else:
                findings.extend(_risks(path, self.original.get(path), latest.get(path)))
        summary = ", ".join(changes)[:1000] or ("Review restricted." if findings else "No net changes.")
        return CheckResult("passed", tuple(findings), summary)
