"""Bounded previews for a session's pending patch or Git changes."""

import json
import os

from .microvm_patch import WorkspacePatch, _Change, _preview_change
from .microvm_workspace import FileEntry, WorkspaceError, exportable, open_parent, path_parts, read_entry
from .sessions import fingerprint
from .trace_payloads import _mask_text
from .worktrees import branch, check_drivers, git, head, revision, validate_workspace

_LIMIT = 128 * 1024
_MAX_FILES = 100
_MAX_BLOB = 512 * 1024


def _visible(path):
    try:
        parts = path_parts(path)
        return (path.isprintable() and _mask_text(path) == path and exportable(parts)
                and not {".cipher", ".codex"}.intersection(p.lower() for p in parts))
    except WorkspaceError:
        return False


def _paths(root, *args):
    return {os.fsdecode(value) for value in git(root, *args, "-z", "--", ".").split(b"\0") if value}


def _objects(root, paths, commit=None):
    command = ("ls-tree", "-rz", commit) if commit else ("ls-files", "--stage", "-z")
    objects = {}
    for line in git(root, *command, "--", ".").split(b"\0"):
        if not line:
            continue
        header, raw = line.split(b"\t", 1)
        path = os.fsdecode(raw)
        if path in paths:
            mode, middle, last = header.split()
            objects[path] = mode, last if commit else middle
    return objects


def _blob(root, value):
    if not value:
        return None
    mode, oid = value
    if mode not in (b"100644", b"100755"):
        raise WorkspaceError("Not a regular file.")
    sha = oid.decode()
    if int(git(root, "cat-file", "-s", sha)) > _MAX_BLOB:
        raise WorkspaceError("Blob exceeds the preview limit.")
    return FileEntry("file", int(mode, 8) & 0o777, git(root, "cat-file", "blob", sha))


def _current(folder, parts):
    try:
        with open_parent(folder, parts) as parent:
            entry = read_entry(parent, parts[-1], limit=_MAX_BLOB)
    except FileNotFoundError:
        return None
    if entry and entry.kind != "file":
        raise WorkspaceError("Symlink targets are private.")
    return entry


def _preview(data, path, folder, base, committed, index, merged):
    parts = path_parts(path)
    versions = {}

    def blob(value):
        if value not in versions:
            versions[value] = _blob(data.workspace, value)
        return versions[value]

    tip = blob(committed.get(path))
    staged = blob(index.get(path))
    current = _current(folder, parts)
    sections = []
    if path in merged:
        sections.append(("Merged", blob(base.get(path)), tip))
    sections.extend([("Staged", tip, staged), ("Working tree", staged, current)])
    record = data.publications.get(path)
    published = (record is not None and record.verified and record.before == fingerprint(tip)
                 and record.after == fingerprint(current))
    owned = tip == staged and ((path in merged and tip == current) or published)
    return _row(path, parts, sections, owned)


def _row(path, parts, sections, owned):
    before, current = sections[0][1], sections[-1][2]
    status = "A" if before is None and current is not None else "D" if before and current is None else "M"
    patches = []
    additions = deletions = 0
    for name, old, new in sections:
        if old == new:
            continue
        patch = _preview_change(_Change(path, parts, old, new), 3)
        patches.append(f"{name}\n{patch}" if name else patch)
        # Count the displayed stages before truncation, excluding the file headers.
        body = patch.partition("\n@@ ")[2]
        additions += body.count("\n+")
        deletions += body.count("\n-")
    return {"path": path, "text": _mask_text("\n".join(patches)).expandtabs(4), "owned": owned,
            "status": status, "additions": additions, "deletions": deletions}


def _bounded(paths, preview, **metadata):
    rows = []
    truncated = False
    remaining = _LIMIT - len(json.dumps({**metadata, "files": [], "truncated": False}))
    for path in paths:
        if len(rows) >= _MAX_FILES:
            truncated = True
            break
        try:
            row = preview(path)
        except (ValueError, OSError):
            row = dict(path=path, text="Preview unavailable for this size or file type.", owned=False)
            truncated = True
        if len(json.dumps(row)) + 2 > remaining:
            truncated = True
            row["text"] = row["text"][:max(0, (remaining - 1024) // 12)] + "\n[Preview truncated]"
        remaining -= len(json.dumps(row)) + 2
        if remaining < 0:
            break
        rows.append(row)
    return {**metadata, "files": rows, "truncated": truncated}


def patch_preview(patch: WorkspacePatch) -> dict:
    """Show the saved before/after bytes without consulting the live folder."""
    visible = {}
    for change in patch._changes:
        if _visible(change.path):
            visible[change.path] = change
            if len(visible) > _MAX_FILES:
                break

    def preview(path):
        change = visible[path]
        for entry in (change.before, change.after):
            if entry and (entry.kind != "file" or len(entry.data) > _MAX_BLOB):
                raise WorkspaceError("Cannot preview this file.")
        return _row(path, change.parts, [("", change.before, change.after)], False)

    return _bounded(visible, preview, pending=True)


def changes(data) -> dict:
    """Keep index edits visible even when the working copy restores the original bytes."""
    validate_workspace(data)
    root = data.workspace
    if revision(root, "rev-parse", "--is-inside-work-tree") != "true":
        return {"files": [], "truncated": False}
    check_drivers(root)
    label = branch(root) or "detached HEAD"
    label = _mask_text(label)[:256] if label.isprintable() else ""
    commit = head(root)
    diff = ("diff", "--name-only", "--relative", "--no-renames", "--no-ext-diff", "--no-textconv")
    paths = (_paths(root, *diff) | _paths(root, *diff, "--cached")
             | _paths(root, "ls-files", "--others", "--exclude-standard"))
    merged = set()
    if data.integrated_commit and commit == data.integrated_commit:
        merged = _paths(root, *diff, data.base_commit, commit)
        paths.update(merged)
    paths = sorted(p for p in paths if _visible(p))
    if not paths:
        return {"branch": label, "files": [], "truncated": False}
    wanted = set(paths[:_MAX_FILES])
    base = _objects(root, wanted, data.base_commit) if merged else {}
    committed = _objects(root, wanted, commit) if commit else {}
    index = _objects(root, wanted)
    folder = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return _bounded(paths, lambda path: _preview(data, path, folder, base, committed, index, merged),
                        branch=label)
    finally:
        os.close(folder)
