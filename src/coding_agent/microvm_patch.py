"""Build a reviewable workspace patch and apply only the changes it describes."""

from __future__ import annotations

import difflib
import hashlib
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .microvm_workspace import (
    FileEntry,
    WorkspaceError,
    decode_manifest,
    exportable,
    open_parent,
    path_parts,
    read_entry,
    symlink_target,
)


MAX_PATCH_PREVIEW = 256 * 1024
MAX_TEXT_DIFF_BYTES = 4 * 1024 * 1024
MAX_TEXT_DIFF_LINES = 25_000


class PatchConflict(WorkspaceError):
    """A local path no longer matches the state from which the patch was built."""


def _merge_lines(path: str, base: FileEntry, ours: FileEntry, theirs: FileEntry) -> FileEntry:
    conflict = PatchConflict(f"Conflicting changes to {path!r}.")

    def lines(entry):
        if (entry.kind != "file" or entry.mode != base.mode or len(entry.data) > MAX_TEXT_DIFF_BYTES
                or b"\0" in entry.data):
            raise conflict
        try:
            rows = entry.data.decode().splitlines(keepends=True)
        except UnicodeDecodeError:
            raise conflict from None
        if len(rows) > MAX_TEXT_DIFF_LINES:
            raise conflict
        return rows

    original = lines(base)
    edits = set()
    for version in (ours, theirs):
        rows = lines(version)
        for op, start, end, first, last in difflib.SequenceMatcher(None, original, rows).get_opcodes():
            if op != "equal":
                edits.add((start, end, tuple(rows[first:last])))

    result = []
    cursor = 0
    insertion = None
    for start, end, replacement in sorted(edits):
        if start < cursor or (start == end and start == insertion):
            raise conflict
        result.extend(original[cursor:start])
        result.extend(replacement)
        cursor = end
        insertion = start if start == end else None
    result.extend(original[cursor:])
    return FileEntry("file", base.mode, "".join(result).encode())


def merge_entries(
    base: dict[str, FileEntry], ours: dict[str, FileEntry], theirs: dict[str, FileEntry],
) -> dict[str, FileEntry]:
    """Merge a child's edits into current parent files without changing either snapshot."""
    merged = dict(ours)
    for path in sorted(base.keys() | theirs.keys()):
        old, current, incoming = base.get(path), ours.get(path), theirs.get(path)
        if old == incoming or current == incoming:
            continue
        if current != old:
            if old is None or current is None or incoming is None:
                raise PatchConflict(f"Conflicting changes to {path!r}.")
            merged[path] = _merge_lines(path, old, current, incoming)
        elif incoming is None:
            del merged[path]
        else:
            merged[path] = incoming
    for path in merged:
        parts = path_parts(path)
        if any("/".join(parts[:i]) in merged for i in range(1, len(parts))):
            raise PatchConflict(f"Conflicting file and directory changes at {path!r}.")
    return merged


@dataclass(frozen=True)
class _Change:
    path: str
    parts: tuple[str, ...]
    before: FileEntry | None
    after: FileEntry | None


@dataclass(frozen=True)
class WorkspacePatch:
    preview: str
    _changes: tuple[_Change, ...]

    @property
    def file_count(self) -> int:
        return len(self._changes)

    @property
    def empty(self) -> bool:
        return not self._changes

    def apply(
        self, root: Path, *, expected_root: os.stat_result | None = None, owner: tuple[int, int] | None = None,
    ) -> None:
        if self.empty:
            return
        try:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as error:
            raise PatchConflict("The local workspace directory has changed or is inaccessible.") from error
        created: list[tuple[str, ...]] = []
        applied: list[tuple[_Change, int | None]] = []
        try:
            if expected_root is not None and not os.path.samestat(expected_root, os.fstat(root_fd)):
                raise PatchConflict("The selected project changed during review.")
            for change in self._changes:
                _check_baseline(root_fd, change)
                _check_symlink(root, change)
            for change in self._changes:
                with open_parent(root_fd, change.parts, created=created, owner=owner) as parent:
                    name = change.parts[-1]
                    if read_entry(parent, name) != change.before:
                        raise PatchConflict(f"Local path {change.path!r} changed after the sandbox started.")
                    permissions = _permissions(parent, name, change.before)
                    _replace(parent, name, change.after, _result_permissions(change, permissions), owner,
                             create=change.before is None)
                    applied.append((change, permissions))
            for change in self._changes:
                _check_symlink(root, change)
        except BaseException as error:
            if _rollback(root_fd, applied, created, owner):
                raise WorkspaceError("The patch failed and could not be fully rolled back. Inspect the local workspace.") from error
            if isinstance(error, OSError):
                raise WorkspaceError("The patch could not be applied. Local changes were rolled back.") from error
            raise
        finally:
            os.close(root_fd)


def build_patch(before: Sequence[object], after: Sequence[object]) -> WorkspacePatch:
    return _diff_entries(decode_manifest(before), decode_manifest(after), context=3)


def build_memory_patch(before: dict[str, FileEntry], after: dict[str, FileEntry]) -> WorkspacePatch:
    """Diff only local memory files. Never include unrelated private lines as context."""
    for files in (before, after):
        for path, entry in files.items():
            parts = path_parts(path)
            if (len(parts) != 3 or parts[:2] != (".cipher", "memory")
                    or not parts[-1].endswith(".md") or entry.kind != "file"):
                raise WorkspaceError("Memory changes must stay in the project memory folder.")
    return _diff_entries(before, after, context=0)


def _diff_entries(baseline: dict[str, FileEntry], result: dict[str, FileEntry], *, context: int) -> WorkspacePatch:
    changes: list[_Change] = []
    sections: list[str] = []
    size = 0
    for path in sorted(baseline.keys() | result.keys()):
        old, new = baseline.get(path), result.get(path)
        if old == new:
            continue
        change = _Change(path, path_parts(path), old, new)
        changes.append(change)
        section = _preview_change(change, context)
        size += len(section.encode("utf-8"))
        if size > MAX_PATCH_PREVIEW:
            raise WorkspaceError("The patch is too large to review. Ask the agent for a smaller set of changes.")
        sections.append(section)
    return WorkspacePatch("".join(sections) if sections else "There are no sandbox changes to apply.", tuple(changes))


def _check_baseline(root: int, change: _Change) -> None:
    try:
        with open_parent(root, change.parts) as parent:
            found = read_entry(parent, change.parts[-1])
    except FileNotFoundError:
        found = None
    except (OSError, WorkspaceError) as error:
        raise PatchConflict(f"Local path {change.path!r} cannot be checked safely.") from error
    if found != change.before:
        raise PatchConflict(f"Local path {change.path!r} changed after the sandbox started.")


def _check_symlink(root: Path, change: _Change) -> None:
    if change.after is None or change.after.kind != "symlink":
        return
    target = symlink_target(change.parts, change.after.data)
    try:
        root_path = root.resolve()
        resolved = (root_path.joinpath(*change.parts[:-1]) / target).resolve()
        relative = resolved.relative_to(root_path)
    except (ValueError, OSError, RuntimeError) as error:
        raise PatchConflict(f"The new symlink at {change.path!r} would resolve outside the local workspace.") from error
    if not exportable(relative.parts):
        raise PatchConflict(f"The new symlink at {change.path!r} would resolve to an excluded local path.")


def _permissions(parent: int, name: str, entry: FileEntry | None) -> int | None:
    if entry is None or entry.kind != "file":
        return None
    return stat.S_IMODE(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)


def _result_permissions(change: _Change, old_mode: int | None) -> int | None:
    if change.after is None or change.after.kind != "file":
        return None
    if change.before is None or old_mode is None:
        return change.after.mode
    permissions = old_mode & 0o777
    if change.before.mode != change.after.mode:
        permissions &= ~0o111
        if change.after.mode == 0o755:
            permissions |= (permissions & 0o444) >> 2
    return permissions


def _replace(parent: int, name: str, entry: FileEntry | None, mode: int | None, owner: tuple[int, int] | None,
             *, create=False) -> None:
    if entry is None:
        os.unlink(name, dir_fd=parent)
        return
    temporary = f".cipher-patch-{uuid4().hex}"
    if entry.kind == "symlink":
        os.symlink(os.fsdecode(entry.data), temporary, dir_fd=parent)
    else:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        if owner and entry.kind == "symlink":
            os.chown(temporary, *owner, dir_fd=parent, follow_symlinks=False)
        if entry.kind == "file":
            with os.fdopen(fd, "wb") as stream:
                stream.write(entry.data)
                if owner:
                    os.fchown(stream.fileno(), *owner)
                os.fchmod(stream.fileno(), entry.mode if mode is None else mode)
        if create:
            # A new destination may have appeared since the baseline check.
            os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            os.unlink(temporary, dir_fd=parent)
        else:
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        raise


def _rollback(
    root: int, applied: list[tuple[_Change, int | None]], created: list[tuple[str, ...]], owner: tuple[int, int] | None,
) -> bool:
    incomplete = False
    for change, mode in reversed(applied):
        try:
            with open_parent(root, change.parts) as parent:
                name = change.parts[-1]
                if read_entry(parent, name) != change.after:
                    incomplete = True
                    continue
                _replace(parent, name, change.before, mode, owner, create=change.after is None)
        except (OSError, WorkspaceError):
            incomplete = True
    for parts in reversed(created):
        try:
            with open_parent(root, parts) as parent:
                os.rmdir(parts[-1], dir_fd=parent)
        except FileNotFoundError:
            continue
        except OSError:
            incomplete = True
    return incomplete


def _safe_text(value: str) -> str:
    return "".join(
        character if character.isprintable() or character in "\n\t" else ascii(character)[1:-1]
        for character in value
    )


def _preview_change(change: _Change, context: int) -> str:
    path = _safe_text(change.path).replace("\n", r"\n").replace("\t", r"\t")
    before, after = change.before, change.after
    lines = [f"diff --git a/{path} b/{path}\n"]
    for label, entry in (("old", before), ("new", after)):
        if entry is not None and (before is None or after is None or before.mode != after.mode):
            mode = f"100{entry.mode:03o}" if entry.kind == "file" else "120000"
            lines.append(f"{label} mode {mode}\n")
    old_data, new_data = before.data if before else b"", after.data if after else b""
    if old_data == new_data:
        return "".join(lines)
    try:
        old_text, new_text = old_data.decode("utf-8"), new_data.decode("utf-8")
        if "\0" in old_text or "\0" in new_text:
            raise ValueError("binary")
    except (UnicodeError, ValueError):
        for label, entry in (("old", before), ("new", after)):
            if entry is not None:
                lines.append(f"Binary {label}: {len(entry.data)} bytes, SHA256 {hashlib.sha256(entry.data).hexdigest()}\n")
        return "".join(lines)
    if len(old_data) + len(new_data) > MAX_TEXT_DIFF_BYTES or old_text.count("\n") + new_text.count("\n") > MAX_TEXT_DIFF_LINES:
        raise WorkspaceError(f"Text changes to {change.path!r} are too large to review.")
    if any(
        not character.isprintable() and character not in "\n\t"
        for value in (old_text, new_text) for character in value
    ):
        lines.append("Control characters and backslashes are shown as escapes.\n")
        old_text = _safe_text(old_text.replace("\\", "\\\\"))
        new_text = _safe_text(new_text.replace("\\", "\\\\"))
    diff = difflib.unified_diff(
        old_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=f"a/{path}" if before else "/dev/null",
        tofile=f"b/{path}" if after else "/dev/null",
        n=context,
    )
    for line in diff:
        lines.append(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n")
    return "".join(lines)
