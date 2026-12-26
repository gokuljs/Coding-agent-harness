"""Isolate one Local action at a time and publish only its checked changes."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .feedback.discovery import IGNORED
from .microvm_patch import PatchConflict, WorkspacePatch, _diff_entries
from .microvm_workspace import (
    MAX_WORKSPACE_BYTES,
    MAX_WORKSPACE_FILES,
    FileEntry,
    WorkspaceError,
    exportable,
    open_parent,
    path_parts,
    read_entry,
    symlink_target,
)
from .task_edits import TaskEdits

_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_GENERATED = (IGNORED - {".git"}) | {"dist", "build", "coverage", "test-results", "playwright-report"}
_DEPENDENCIES = {".venv", "node_modules"}


@contextmanager
def _directory(path: Path, expected: os.stat_result):
    fd = os.open(path, _DIRECTORY)
    try:
        if not os.path.samestat(expected, os.fstat(fd)):
            raise PatchConflict("The workspace directory changed during this task.")
        yield fd
    finally:
        os.close(fd)


@dataclass
class _Snapshot:
    files: dict[str, FileEntry] = field(default_factory=dict)
    directories: dict[str, os.stat_result] = field(default_factory=dict)
    dependencies: list[tuple[str, ...]] = field(default_factory=list)
    identity: os.stat_result | None = None

    def advance(self, root: Path, files: WorkspacePatch, created: tuple[str, ...], removed: tuple[str, ...]) -> None:
        """Advance this chat by exactly its published edits, never a fresh scan."""
        additions = {}
        if created:
            if self.identity is None:
                raise PatchConflict("This snapshot has no original workspace.")
            with _directory(root, self.identity) as fd:
                for path in created:
                    with open_parent(fd, (*path_parts(path), ".")) as parent:
                        additions[path] = os.fstat(parent)
        for change in files._changes:
            if change.after is None:
                self.files.pop(change.path, None)
            else:
                self.files[change.path] = change.after
        for path in removed:
            self.directories.pop(path, None)
        self.directories.update(additions)


def _raise(error: OSError) -> None:
    raise error


def _scan(root: int, *, source: bool) -> _Snapshot:
    """Never follow a symlink, including a directory replaced during traversal."""
    snapshot = _Snapshot(identity=os.fstat(root))
    remaining = MAX_WORKSPACE_BYTES
    for folder, dirs, files, fd in os.fwalk(".", dir_fd=root, follow_symlinks=False, onerror=_raise):
        relative = Path(folder)
        for name in [*dirs, *files]:
            path = str(relative / name)
            parts = path_parts(path)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if name in dirs and (name.lower() in _GENERATED or not stat.S_ISDIR(info.st_mode)):
                dirs.remove(name)
            if name.lower() in _GENERATED and stat.S_ISDIR(info.st_mode):
                if name.lower() in _DEPENDENCIES:
                    snapshot.dependencies.append(parts)
                continue
            if not exportable(parts):
                if not source:
                    raise WorkspaceError(f"Cannot publish protected path {path!r}.")
                if name in dirs:
                    dirs.remove(name)
                continue
            if len(snapshot.files) + len(snapshot.directories) >= MAX_WORKSPACE_FILES:
                raise WorkspaceError("Too many entries for a Local task working copy.")
            if stat.S_ISDIR(info.st_mode):
                snapshot.directories[path] = info
                continue
            if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                if source:
                    continue
                raise WorkspaceError(f"Cannot publish a hard link at {path!r}.")
            if source and not (stat.S_ISLNK(info.st_mode) or stat.S_ISREG(info.st_mode)):
                continue
            entry = read_entry(fd, name, limit=remaining)
            if entry is None:
                raise WorkspaceError(f"File {path!r} changed during the Local snapshot.")
            if entry.kind == "symlink":
                try:
                    symlink_target(parts, entry.data)
                except WorkspaceError:
                    if source:
                        continue
                    raise
            remaining -= len(entry.data)
            snapshot.files[path] = entry
    return snapshot


def _copy_dependency(source: int, destination: int, parts: tuple[str, ...]) -> None:
    """Copy installed packages separately from source. Never link host files."""
    with open_parent(source, (*parts, ".")) as base:
        for folder, dirs, files, fd in os.fwalk(".", dir_fd=base, onerror=_raise):
            relative = Path(folder).parts
            protected = tuple(p for p in relative if p != "node_modules")
            full = (*parts, *relative)
            with open_parent(destination, full) as parent:
                os.mkdir(full[-1], dir_fd=parent)
            with open_parent(destination, (*full, ".")) as out:
                for name in dirs[:]:
                    if name != "node_modules" and not exportable((*protected, name)):
                        dirs.remove(name)
                    elif stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                        dirs.remove(name)
                        files.append(name)
                for name in files:
                    local = (*relative, name)
                    if not exportable((*protected, name)):
                        continue
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if info.st_nlink != 1 or not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                        continue
                    entry = read_entry(fd, name)
                    if entry is None:
                        continue
                    if entry.kind == "symlink":
                        try:
                            target = symlink_target(local, entry.data)
                        except WorkspaceError:
                            # A venv normally points to the installed interpreter,
                            # which the launcher already permits read-only access to.
                            if parts[-1] != ".venv" or relative != ("bin",) or (
                                os.fsdecode(entry.data) != sys._base_executable
                            ):
                                continue
                            target = sys._base_executable
                        os.symlink(target, name, dir_fd=out)
                    else:
                        _write(out, name, entry)


def _write(parent: int, name: str, entry: FileEntry) -> None:
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, entry.mode, dir_fd=parent)
    with os.fdopen(fd, "wb") as stream:
        stream.write(entry.data)


@dataclass
class _Packages:
    saved: set[tuple[str, ...]] = field(default_factory=set)
    removed: set[tuple[str, ...]] = field(default_factory=set)
    storage: tempfile.TemporaryDirectory | None = None

    def close(self):
        if self.storage:
            self.storage.cleanup()


class TaskDependencies:
    """Share installed packages through private copies, never through live mounts."""

    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        self.identity = root.stat()
        self.current = _Packages()

    def installed_paths(self) -> dict[Path, Path]:
        """Map workspace package directories to their last successful private contents."""
        if not self.current.storage:
            return {}
        cache = Path(self.current.storage.name).resolve()
        return {self.root.joinpath(*parts): cache.joinpath(*parts) for parts in self.current.saved}

    def restore(self, source: int, work: int, snapshot: _Snapshot) -> None:
        packages = self.current
        for parts in set(snapshot.dependencies) - packages.saved - packages.removed:
            _copy_dependency(source, work, parts)
        if packages.storage:
            cache = os.open(packages.storage.name, _DIRECTORY)
            try:
                for parts in packages.saved:
                    # Never recreate a deleted parent or follow a substituted link.
                    if len(parts) == 1 or "/".join(parts[:-1]) in snapshot.directories:
                        _copy_dependency(cache, work, parts)
            finally:
                os.close(cache)

    def stage(self, work: int, before: _Snapshot, after: _Snapshot) -> _Packages:
        saved = set(after.dependencies)
        previous = self.current.removed | self.current.saved | set(before.dependencies)
        packages = _Packages(saved, previous - saved)
        if not saved:
            return packages
        packages.storage = tempfile.TemporaryDirectory(prefix="cipher-packages-")
        try:
            destination = os.open(packages.storage.name, _DIRECTORY)
            try:
                for parts in saved:
                    with open_parent(destination, parts, created=[]):
                        _copy_dependency(work, destination, parts)
            finally:
                os.close(destination)
        except BaseException:
            packages.close()
            raise
        return packages

    def close(self):
        self.current.close()
        self.current = _Packages()


def _reset(work: int, snapshot: _Snapshot) -> None:
    # Keep the top directory stable for the sandbox launcher. Never trust a
    # previous action to have left the right contents or even the right types.
    for name in os.listdir(work):
        if stat.S_ISDIR(os.stat(name, dir_fd=work, follow_symlinks=False).st_mode):
            shutil.rmtree(name, dir_fd=work)
        else:
            os.unlink(name, dir_fd=work)
    for path in sorted(snapshot.directories):
        parts = path_parts(path)
        with open_parent(work, parts) as parent:
            os.mkdir(parts[-1], dir_fd=parent)
    for path, entry in snapshot.files.items():
        parts = path_parts(path)
        with open_parent(work, parts) as parent:
            if entry.kind == "symlink":
                os.symlink(os.fsdecode(entry.data), parts[-1], dir_fd=parent)
            else:
                _write(parent, parts[-1], entry)


@dataclass(frozen=True)
class TaskChanges:
    _task: TaskWorkspace
    _action: int
    _files: WorkspacePatch
    _created: tuple[str, ...]
    _removed: tuple[str, ...]
    needs_approval: bool

    @property
    def file_count(self) -> int:
        return self._files.file_count

    @property
    def empty(self) -> bool:
        return self._files.empty and not self._created and not self._removed

    @property
    def preview(self) -> str:
        lines = [f"Create directory {path!r}" for path in self._created]
        lines.extend(f"Delete directory {path!r}" for path in self._removed)
        if not self._files.empty:
            lines.append(self._files.preview)
        return "\n".join(lines)

    def _check_parents(self, root: int, before: _Snapshot) -> None:
        touched = set(self._created) | set(self._removed) | {c.path for c in self._files._changes}
        ancestors = {str(p) for path in touched for p in Path(path).parents}
        # Check all descendants before publishing any file deletion. Even an
        # excluded file must prevent us from deleting its parent directory.
        contents = {path: set() for path in self._removed}
        if contents:
            for path in touched:
                if path in before.files or path in before.directories:
                    parent = str(Path(path).parent)
                    if parent in contents:
                        contents[parent].add(Path(path).name)
        for path in (ancestors | contents.keys()) & before.directories.keys():
            with open_parent(root, (*path_parts(path), ".")) as fd:
                if not os.path.samestat(before.directories[path], os.fstat(fd)):
                    raise PatchConflict(f"Workspace directory {path!r} was replaced.")
                if path in contents and set(os.listdir(fd)) != contents[path]:
                    raise PatchConflict(f"Workspace directory {path!r} has unreviewed entries.")

    def apply(self) -> None:
        task = self._task
        if task._action != self._action or task._before is None:
            raise PatchConflict("This task action is no longer current.")
        before = task._before
        task._before = None
        try:
            with _directory(task.root, task._identity) as root:
                self._check_parents(root, before)
                created = []
                try:
                    for path in self._created:
                        parts = path_parts(path)
                        with open_parent(root, parts) as parent:
                            os.mkdir(parts[-1], dir_fd=parent)
                        created.append(parts)
                    self._files.apply(task.root, expected_root=task._identity)
                except BaseException:
                    for parts in reversed(created):
                        with open_parent(root, parts) as parent:
                            os.rmdir(parts[-1], dir_fd=parent)
                    raise
                # rmdir never deletes an unexpected file or follows a symlink.
                for path in self._removed:
                    parts = path_parts(path)
                    with open_parent(root, parts) as parent:
                        os.rmdir(parts[-1], dir_fd=parent)
        except OSError as error:
            raise PatchConflict("A workspace directory changed during the action.") from error
        for change in self._files._changes:
            task._edits.applied(
                change.path, change.before.data if change.before else None, change.after.data if change.after else None,
            )
        # Swap only after the source patch succeeds. Clean up the old version
        # on the next preparation thread, outside the approval event loop.
        if task._staged is not None:
            task._dependencies.current, task._staged = task._staged, task._dependencies.current


class TaskWorkspace:
    """A stable private path, refreshed before each action, never a live mount."""

    def __init__(self, root: Path, *, dependencies: TaskDependencies | None = None):
        self.root = root.resolve(strict=True)
        self._identity = self.root.stat()
        self._owns_dependencies = dependencies is None
        self._dependencies = dependencies or TaskDependencies(self.root)
        if not os.path.samestat(self._identity, self._dependencies.identity):
            raise PatchConflict("The selected workspace changed. Start a new session.")
        self._staged: _Packages | None = None
        self._edits = TaskEdits(self.root)
        self._storage = tempfile.TemporaryDirectory(prefix="cipher-task-")
        self.path = Path(self._storage.name).resolve() / "workspace"
        if self.path.is_relative_to(self.root):
            self._storage.cleanup()
            raise WorkspaceError("The private task directory must be outside the selected workspace.")
        self.path.mkdir()
        self._work_identity = self.path.stat()
        self._action = 0
        self._before: _Snapshot | None = None

    def prepare(self, *, dependencies: bool = True, baseline: _Snapshot | None = None) -> Path:
        self._action += 1
        self._before = None
        if self._staged:
            self._staged.close()
            self._staged = None
        with _directory(self.root, self._identity) as root, _directory(self.path, self._work_identity) as work:
            snapshot = _scan(root, source=True) if baseline is None else baseline
            if snapshot.identity is None or not os.path.samestat(self._identity, snapshot.identity):
                raise PatchConflict("This chat belongs to a different workspace.")
            _reset(work, snapshot)
            if dependencies:
                self._dependencies.restore(root, work, snapshot)
        self._edits.known.update(snapshot.files)
        self._before = snapshot
        return self.path

    def changes(self, *, retain_dependencies: bool = False) -> TaskChanges:
        before = self._before
        if before is None:
            raise PatchConflict("No Local action is pending.")
        with _directory(self.path, self._work_identity) as work:
            after = _scan(work, source=False)
            if retain_dependencies:
                if self._staged:
                    raise PatchConflict("The packages for this action were already staged.")
                self._staged = self._dependencies.stage(work, before, after)
        patch = _diff_entries(before.files, after.files, context=3)
        created = tuple(sorted(after.directories.keys() - before.directories.keys()))
        removed = tuple(sorted(before.directories.keys() - after.directories.keys(), reverse=True))
        review = bool(removed)
        for change in patch._changes:
            old, new = change.before, change.after
            if new is None or new.kind != "file" or (old and old.kind != "file"):
                review = True
            elif self._edits.needs_review(change.path, old.data if old else None, new.data):
                review = True
        return TaskChanges(self, self._action, patch, created, removed, review)

    def close(self) -> None:
        self._before = None
        if self._staged:
            self._staged.close()
            self._staged = None
        if self._owns_dependencies:
            self._dependencies.close()
        self._storage.cleanup()
