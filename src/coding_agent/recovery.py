"""Keep the exact proposed changes private until the user reviews them."""

import os
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from . import session_store
from .local_actions import _blocking
from .microvm_patch import PatchConflict, WorkspacePatch, build_patch
from .microvm_workspace import MAX_WORKSPACE_FILES, WorkspaceError, exportable, open_parent, path_parts, read_entry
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


def _directories(changes, created, removed):
    paths = {change.path for change in changes}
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
    if (_directories(files._changes, created, removed) != record.parents.keys()
            or any(record.parents[path] is not None for path in created)
            or any(record.parents[path] is None for path in removed)):
        raise WorkspaceError("Invalid directory identities in the saved proposal.")
    return Proposal(files, record.reason, root, expected, record.parents, created, removed, record.blocked)


def _table(db):
    db.execute("CREATE TABLE IF NOT EXISTS pending (session_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS pending_writes (session_id TEXT PRIMARY KEY)")


def mark_applying(session_id: str) -> None:
    """Commit the marker before touching the checkout, without rewriting the file blobs."""
    with session_store.connect() as db:
        _table(db)
        result = db.execute("INSERT OR REPLACE INTO pending_writes SELECT session_id FROM pending WHERE session_id=?",
                            (session_id,))
        if not result.rowcount:
            raise PatchConflict("The saved proposal is no longer available.")


def _matches_after(fd, change):
    try:
        with open_parent(fd, change.parts) as parent:
            limit = len(change.after.data) if change.after else 0
            return read_entry(parent, change.parts[-1], limit=limit) == change.after
    except FileNotFoundError:
        return change.after is None
    except (OSError, WorkspaceError):
        # Unsafe, inaccessible or larger files remain conflicts against the
        # original baseline. Never adopt their current contents as reviewed.
        return False


def _remaining(proposal: Proposal, record: _Record) -> _Record | None:
    if proposal.blocked:
        return record
    try:
        current = _inspect(proposal.root, proposal.expected, record.parents)
    except PatchConflict:
        return record
    removed = set(record.removed)
    for path, expected in record.parents.items():
        if expected is not None and _identity(current.get(path)) != expected:
            if path not in removed or path in current:
                return record  # An original parent was replaced. Keep the conflict.
    with _directory(proposal.root, proposal.expected) as fd:
        changes = [c for c in proposal.files._changes if not _matches_after(fd, c)]
    created = tuple(path for path in record.created if path not in current)
    removed = tuple(path for path in record.removed if path in current)
    if not (changes or created or removed):
        return None
    # Pin any directories already created by the interrupted write. The next
    # approval must still see these exact parents and the original file bytes.
    paths = _directories(changes, created, removed)
    parents = {p: _identity(current.get(p)) for p in paths}
    if (len(changes) == proposal.files.file_count and parents == record.parents
            and created == record.created and removed == record.removed):
        return record
    pending = {c.path for c in changes}
    return record.model_copy(update={
        "before": [entry for entry in record.before if entry["path"] in pending],
        "after": [entry for entry in record.after if entry["path"] in pending],
        "parents": parents, "created": created, "removed": removed,
    })


def remember(session_id: str, root: Path, patch: WorkspacePatch, reason: str, *,
             local: TaskChanges | None = None, guest_root: os.stat_result | None = None,
             blocked: bool = False) -> Proposal:
    session_store.directory(root)
    created = local._created if local else ()
    removed = local._removed if local else ()
    paths = _directories(patch._changes, created, removed)
    if local:
        task = local._task
        if task.root != root or task._before is None or task._action != local._action:
            raise PatchConflict("The original local workspace is unavailable.")
        expected = task._identity
        directories = task._before.directories
    else:
        if guest_root is None:
            raise PatchConflict("The original guest workspace is unavailable.")
        expected = guest_root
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
        db.execute("DELETE FROM pending_writes WHERE session_id=?", (session_id,))
    return proposal


def load(session_id: str, root: Path) -> Proposal | None:
    session_store.directory(root)
    with session_store.connect() as db:
        _table(db)
        row = db.execute("SELECT payload, pending_writes.session_id FROM pending "
                         "LEFT JOIN pending_writes USING(session_id) WHERE pending.session_id=?", (session_id,)).fetchone()
    if row is None:
        return None
    try:
        record = _Record.model_validate_json(row[0])
    except ValidationError:
        raise WorkspaceError("Cannot read the saved proposal.") from None
    proposal = _proposal(root, record)
    if row[1] is None:
        return proposal
    remaining = _remaining(proposal, record)
    with session_store.connect() as db:
        if remaining is None:
            db.execute("DELETE FROM pending WHERE session_id=?", (session_id,))
        elif remaining is not record:
            proposal = _proposal(root, remaining)
            db.execute("UPDATE pending SET payload=? WHERE session_id=?", (remaining.model_dump_json(), session_id))
        db.execute("DELETE FROM pending_writes WHERE session_id=?", (session_id,))
    return proposal if remaining else None


def forget(session_id: str) -> None:
    with session_store.connect() as db:
        _table(db)
        db.execute("DELETE FROM pending_writes WHERE session_id=?", (session_id,))
        db.execute("DELETE FROM pending WHERE session_id=?", (session_id,))
