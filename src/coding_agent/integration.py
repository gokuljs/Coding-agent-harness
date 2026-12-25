"""Combine attributable changes in a disposable worktree before local publication."""

import fcntl
import os
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .local_actions import _blocking
from .microvm_workspace import FileEntry, exportable, open_parent, path_parts, read_entry
from .sessions import SessionError, fingerprint
from .worktrees import activity_lease, branch, check_drivers, git, head, revision, validate_workspace

_AUTHOR = {"GIT_AUTHOR_NAME": "Cipher", "GIT_AUTHOR_EMAIL": "cipher@localhost",
           "GIT_COMMITTER_NAME": "Cipher", "GIT_COMMITTER_EMAIL": "cipher@localhost"}


@dataclass(frozen=True)
class Result:
    status: str
    message: str


class _Waiting(Exception):
    """No decision is needed. Retry when the parent is available."""


def _paths(output):
    return {os.fsdecode(path) for path in output.split(b"\0") if path}


def _changed(root, old, new):
    return _paths(git(root, "diff", "--name-only", "--no-renames", "-z", old, new, "--"))


def _repo_ready(root):
    check_drivers(root)
    admin = Path(revision(root, "rev-parse", "--absolute-git-dir"))
    if any((admin / name).exists() for name in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD",
            "rebase-merge", "rebase-apply", "sequencer", "index.lock")):
        raise _Waiting("Waiting for the current Git operation to finish.")
    # Git status can hide an edit when these index flags are set.
    if any(item and not item.startswith(b"H ") for item in git(root, "ls-files", "-vz").split(b"\0")):
        raise SessionError("A sparse, unmerged or hidden index entry prevents a safe merge.")


def _parent(data, expected=None):
    validate_workspace(data)
    root = data.original_checkout
    if branch(root) != data.parent_branch:
        raise _Waiting("Waiting for the original parent branch to be checked out.")
    _repo_ready(root)
    if git(root, "status", "--porcelain", "-z", "-uall", "--ignore-submodules=none"):
        raise _Waiting("Waiting for the parent checkout and index to be clean. Your edits are untouched.")
    current = head(root)
    if not current or (expected and expected != current):
        raise _Waiting("The parent moved. Recheck the new revision before merging.")
    if git(root, "merge-base", "--is-ancestor", data.integrated_commit or data.base_commit,
           current, check=False) is None:
        raise SessionError("The parent history changed. Review the session branch before merging.")
    return current


def _commit(root, tree, parents, message):
    arguments = [option for sha in parents for option in ("-p", sha)]
    return git(root, "commit-tree", tree, *arguments, "-m", message, env=_AUTHOR).decode().strip()


def _fingerprints(root, tree, paths):
    result = {}
    for item in git(root, "ls-tree", "-rz", tree).split(b"\0"):
        if not item:
            continue
        fields, raw = item.split(b"\t", 1)
        path = os.fsdecode(raw)
        if path not in paths:
            continue
        mode, kind, oid = fields.split()
        if kind != b"blob" or mode not in (b"100644", b"100755", b"120000"):
            raise SessionError("Cannot attribute a non-file Git change to this session.")
        entry = (("symlink", 0o777) if mode == b"120000" else ("file", int(mode, 8) & 0o777))
        result[path] = fingerprint(FileEntry(*entry, git(root, "cat-file", "blob", oid.decode())))
    return result


def _tracked_state(root, target, env=None):
    if git(root, "diff", "--no-ext-diff", "--no-textconv", "--quiet", target, "--",
           env=env, check=False) is None or git(root, "ls-files", "--others", "--exclude-standard", "-z", env=env):
        raise SessionError("The worktree contains changes outside the verified result.")


def _index_entries(root, records, base):
    entries = []
    folder = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for path, change in records.items():
            parts = path_parts(path)
            try:
                with open_parent(folder, parts) as parent:
                    entry = read_entry(parent, parts[-1])
            except FileNotFoundError:
                entry = None
            if fingerprint(entry) != change.after:
                raise SessionError("A published file changed. Review the session worktree.")
            if entry is None:
                mode, oid = b"0", b"0" * len(base)
            else:
                mode = b"120000" if entry.kind == "symlink" else b"100755" if entry.mode == 0o755 else b"100644"
                oid = git(root, "hash-object", "-w", "--stdin", stdin=entry.data).strip()
            entries.append(mode + b" " + oid + b"\t" + os.fsencode(path) + b"\0")
    finally:
        os.close(folder)
    return b"".join(entries)


def _child_tree(data, index):
    """Stage only recorded paths in a throwaway index and compare raw Git blobs on both sides."""
    root = data.checkout
    base = data.integrated_commit or data.base_commit
    _repo_ready(root)
    if head(root) != base or git(root, "diff", "--cached", "--quiet", base, "--", check=False) is None:
        raise SessionError("The child branch or its index changed outside this session.")
    selected = data.workspace.relative_to(root)
    records = {}
    for path, change in data.publications.items():
        if not change.verified or not exportable(path_parts(path)):
            raise SessionError("Only verified changes attributable to this session can merge.")
        records[str(selected / path)] = change
    env = {"GIT_INDEX_FILE": str(index)}
    git(root, "read-tree", base, env=env)
    git(root, "update-index", "-z", "--index-info", env=env, stdin=_index_entries(root, records, base))
    tree = git(root, "write-tree", env=env).decode().strip()
    before = _fingerprints(root, base, records)
    if (_changed(root, base, tree) != records.keys()
            or any(before.get(path) != change.before for path, change in records.items())):
        raise SessionError("The child's edits no longer match the published files. Review the worktree.")
    _tracked_state(root, tree, env)
    return tree


def _finish(saved, index):
    """Advance only the session branch. No user index is staged or reset."""
    data = saved.data
    child, source = data.checkout, data.pending_commit
    base = data.integrated_commit or data.base_commit
    if head(child) == base:
        if _child_tree(data, index) != revision(child, "rev-parse", source + "^{tree}"):
            raise SessionError("The parent already merged this change. Review the updated child separately.")
        location = Path(revision(child, "rev-parse", "--absolute-git-dir")) / "index"
        # Use Git's own index locking convention. Keep external staging from
        # slipping between the final check and installation of our exact tree.
        lock = location.with_name("index.lock")
        with lock.open("xb") as stream:
            try:
                if (branch(child) != data.branch
                        or git(child, "diff", "--cached", "--quiet", base, "--", check=False) is None):
                    raise SessionError("The session branch or index changed during integration.")
                stream.write(index.read_bytes())
                stream.flush()
                os.fsync(stream.fileno())
                git(child, "update-ref", "refs/heads/" + data.branch, source, base)
                os.replace(lock, location)
            except BaseException:
                lock.unlink(missing_ok=True)
                raise
    elif head(child) != source:
        raise SessionError("Review the changed child branch before continuing.")
    data.integrated_commit = source
    data.pending_commit = None
    data.publications.clear()
    data.integration = "integrated"
    saved.checkpoint()
    return Result("integrated", f"Merged into {data.parent_branch} locally. The session worktree is available for resume.")


def _reserve(stack, saved, index):
    data = saved.data
    # Serialize builders separately from the short lease against parent
    # writes. The original chat may start work while checks run elsewhere.
    device, inode = data.original_identity
    path = saved.path.parent / f"merge-{device}-{inode}.lock"
    lock = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stack.callback(os.close, lock)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise _Waiting("Another session is merging. Waiting for its result.") from None
    activity = activity_lease(stack, data.original_checkout)
    if not activity or not activity.acquire():
        raise _Waiting("Waiting for the parent session to finish its task.")
    latest = _parent(data)
    if data.pending_commit and data.tested_commit:
        if git(data.original_checkout, "merge-base", "--is-ancestor", data.tested_commit, latest,
               check=False) is not None:
            return _finish(saved, index)
        # An interrupted attempt never grants permission for the next one.
        data.pending_commit = None
    activity.release()
    return latest, activity


def _prepare(stack, saved, latest, index, tree):
    data = saved.data
    base = data.integrated_commit or data.base_commit
    candidate = _child_tree(data, index)
    source = _commit(data.checkout, candidate, [base], f"Apply verified changes from session {saved.id[:8]}")
    parent = data.original_checkout
    git(parent, "worktree", "add", "--detach", "--", str(tree), latest)
    stack.callback(git, parent, "worktree", "remove", "--force", "--", str(tree))
    if latest != base:
        git(tree, "merge", "--no-commit", "--no-ff", "--no-autostash", source, env=_AUTHOR)
    else:
        git(tree, "merge", "--ff-only", "--no-autostash", source, env=_AUTHOR)
    combined = git(tree, "write-tree").decode().strip()
    tested = source if latest == base else _commit(tree, combined, [latest, source],
                                                   f"Merge session {saved.id[:8]} into {data.parent_branch}")
    selected = data.workspace.relative_to(data.checkout)
    changed = _changed(tree, latest, tested)
    if not changed or not all(Path(p).is_relative_to(selected) for p in changed):
        raise SessionError("The combined result has no changes or affects files outside the selected directory.")
    paths = sorted(str(Path(p).relative_to(selected)) for p in changed)
    _tracked_state(tree, tested)
    return source, tested, paths


def _publish(saved, latest, activity, index, tree, source, tested):
    data = saved.data
    _tracked_state(tree, tested)
    if git(tree, "write-tree").decode().strip() != revision(tree, "rev-parse", tested + "^{tree}"):
        raise SessionError("The verified candidate index changed.")
    if _child_tree(data, index) != revision(tree, "rev-parse", source + "^{tree}"):
        raise SessionError("The child changed after verification.")
    if not activity.acquire():
        raise _Waiting("The parent started a task. Recheck when it finishes.")
    _parent(data, latest)
    data.pending_commit, data.tested_commit = source, tested
    saved.checkpoint()
    git(data.original_checkout, "merge", "--ff-only", "--no-overwrite-ignore", "--no-autostash",
        tested, env=_AUTHOR)
    if head(data.original_checkout) != tested:
        raise SessionError("Could not confirm the local merge. Review the parent checkout.")
    return _finish(saved, index)


async def integrate(saved, verify, resolve=None, approve=None):
    """Try one integration. The caller retries waiting sessions after the parent becomes available."""
    data = saved.data
    if data.checkout == data.original_checkout:
        return Result("primary", "This session uses the original checkout.")
    if not data.publications and not data.pending_commit:
        return Result("unchanged", "There are no changes to merge.")
    stack = ExitStack()
    try:
        directory = Path(stack.enter_context(TemporaryDirectory(dir=saved.path.parent))).resolve()
        index, tree = directory / "index", directory / "combined"
        reservation = await _blocking(_reserve, stack, saved, index)
        if isinstance(reservation, Result):
            return reservation
        latest, activity = reservation
        source, tested, paths = await _blocking(_prepare, stack, saved, latest, index, tree)
        workspace = tree / data.workspace.relative_to(data.checkout)
        if not verify or await verify(workspace, paths) is not True:
            return Result("blocked", "Combined verification did not pass. Review the checks and retry.")
        return await _blocking(_publish, saved, latest, activity, index, tree, source, tested)
    except _Waiting as error:
        return Result("waiting", str(error))
    except SessionError as error:
        return Result("blocked", str(error))
    except (OSError, ValueError, RuntimeError):
        return Result("blocked", "Could not verify the integration safely. Review the worktree before retrying.")
    finally:
        await _blocking(stack.close)
