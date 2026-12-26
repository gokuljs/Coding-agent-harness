"""Keep the exact proposed changes private until the user reviews them."""

import os
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from . import session_store
from .local_actions import _blocking
from .microvm_patch import PatchConflict, WorkspacePatch, build_patch
from .microvm_workspace import MAX_WORKSPACE_FILES, WorkspaceError, exportable, open_parent, path_parts
from .task_workspace import TaskChanges, TaskWorkspace, _directory, _Snapshot
from .workspace_identity import Identity


class _Record(BaseModel, strict=True, extra="forbid"):
    root: str
    identity: Identity
    parents: dict[str, Identity | None]
    before: list[dict]
    after: list[dict]
    created: tuple[str, ...]
    removed: tuple[str, ...]
    reason: str
    blocked: bool


def _identity(info):
    return (info.st_dev, info.st_ino) if info else None


def _directories(files, created, removed):
    paths = {change.path for change in files._changes}
    dirs = set(created) | set(removed)
    if (len(dirs) != len(created) + len(removed) or len(dirs) > MAX_WORKSPACE_FILES
            or any(not exportable(path_parts(path)) for path in dirs)):
        raise WorkspaceError("Invalid proposed directory changes.")
    dirs.update(str(p) for path in paths | dirs for p in Path(path).parents if p != Path("."))
    if paths & dirs:
        raise WorkspaceError("A proposed file conflicts with a directory.")
    return dirs


def _inspect(root, expected, paths):
    try:
        if root.resolve() != root:
            raise PatchConflict("The project path changed.")
        with _directory(root, expected) as fd:
            found = {}
            for path in paths:
                try:
                    with open_parent(fd, (*path_parts(path), ".")) as parent:
                        found[path] = os.fstat(parent)
                except FileNotFoundError:
                    pass
            return found
    except OSError as exc:
        raise PatchConflict("A proposed directory is no longer accessible.") from exc


@dataclass(frozen=True)
class Proposal:
    files: WorkspacePatch
    reason: str
    root: Path
    expected: os.stat_result
    parents: dict[str, Identity | None]
    created: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    blocked: bool = False

    @property
    def preview(self) -> str:
        lines = [f"Create directory {path!r}" for path in self.created]
        lines.extend(f"Delete directory {path!r}" for path in self.removed)
        if not self.files.empty:
            lines.append(self.files.preview)
        return "\n".join(lines)

    async def apply(self) -> None:
        if self.blocked:
            raise PatchConflict("The guest could not confirm isolation. This proposal cannot be applied.")
        await _blocking(self._apply)

    def _apply(self):
        current = _inspect(self.root, self.expected, self.parents)
        for path, expected in self.parents.items():
            if _identity(current.get(path)) != expected:
                raise PatchConflict(f"Workspace directory {path!r} changed after the task started.")
        if not (self.created or self.removed):
            self.files.apply(self.root, expected_root=self.expected)
            return
        # Reconstruct just the reviewed baseline. TaskChanges also checks for
        # unreviewed entries in removed directories before touching any files.
        work = TaskWorkspace(self.root)
        try:
            if not os.path.samestat(work._identity, self.expected):
                raise PatchConflict("The project changed during review.")
            work._before = _Snapshot({c.path: c.before for c in self.files._changes if c.before}, current)
            TaskChanges(work, work._action, self.files, self.created, self.removed, True).apply()
        finally:
            work.close()


def _proposal(root: Path, record: _Record) -> Proposal:
    expected = root.stat()
    if str(root) != record.root or root.resolve() != root or _identity(expected) != record.identity:
        raise PatchConflict("The proposal belongs to another workspace.")
    # The same manifest validator and diff generator serve live and recovered
    # patches. Never trust a separately stored preview or filesystem path.
    files = build_patch(record.before, record.after)
    created, removed = record.created, record.removed
    if (_directories(files, created, removed) != record.parents.keys()
            or any(record.parents[path] is not None for path in created)
            or any(record.parents[path] is None for path in removed)):
        raise WorkspaceError("Invalid directory identities in the saved proposal.")
    return Proposal(files, record.reason, root, expected, record.parents, created, removed, record.blocked)


def _table(db):
    db.execute("CREATE TABLE IF NOT EXISTS pending (session_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")


def remember(session_id: str, root: Path, patch: WorkspacePatch, reason: str, *,
             local: TaskChanges | None = None, blocked: bool = False) -> Proposal:
    session_store.directory(root)
    created = local._created if local else ()
    removed = local._removed if local else ()
    paths = _directories(patch, created, removed)
    if local:
        task = local._task
        if task.root != root or task._before is None or task._action != local._action:
            raise PatchConflict("The original local workspace is unavailable.")
        expected = task._identity
        directories = task._before.directories
    else:
        expected = root.stat()
        directories = _inspect(root, expected, paths)
    record = _Record(
        root=str(root), identity=_identity(expected), parents={path: _identity(directories.get(path)) for path in paths},
        before=[c.before.wire(c.path) for c in patch._changes if c.before],
        after=[c.after.wire(c.path) for c in patch._changes if c.after],
        created=created, removed=removed, reason=reason, blocked=blocked,
    )
    proposal = _proposal(root, record)
    with session_store.connect() as db:
        _table(db)
        db.execute("INSERT OR REPLACE INTO pending VALUES (?, ?)", (session_id, record.model_dump_json()))
    return proposal


def load(session_id: str, root: Path) -> Proposal | None:
    session_store.directory(root)
    with session_store.connect() as db:
        _table(db)
        row = db.execute("SELECT payload FROM pending WHERE session_id=?", (session_id,)).fetchone()
    if row is None:
        return None
    try:
        record = _Record.model_validate_json(row[0])
    except ValidationError:
        raise WorkspaceError("Cannot read the saved proposal.") from None
    return _proposal(root, record)


def forget(session_id: str) -> None:
    with session_store.connect() as db:
        _table(db)
        db.execute("DELETE FROM pending WHERE session_id=?", (session_id,))
