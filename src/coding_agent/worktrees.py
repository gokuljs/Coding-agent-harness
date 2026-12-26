"""Reserve physical checkouts across workers and create private Git worktrees."""

import fcntl
import os
import subprocess
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from pydantic import BaseModel

Identity = tuple[int, int]


class SessionError(ValueError):
    """A session or its workspace cannot be opened safely."""


class Workspace(BaseModel):
    workspace: Path
    identity: Identity
    # Older snapshots only have the selected directory and its identity.
    original_workspace: Path | None = None
    original_workspace_identity: Identity | None = None
    checkout: Path | None = None
    checkout_identity: Identity | None = None
    original_checkout: Path | None = None
    original_identity: Identity | None = None
    project_identity: Identity | None = None
    parent_branch: str | None = None
    base_commit: str | None = None
    branch: str | None = None
    pending_commit: str | None = None
    tested_commit: str | None = None
    integrated_commit: str | None = None
    integration: str = "primary"


def identity(path: Path) -> Identity:
    info = path.stat()
    return info.st_dev, info.st_ino


def git(root, *args, stdin=None, check=True, env=None):
    # Never inherit an alternate index, credentials, a working tree override,
    # hooks, or a configured remote transport from the launching shell.
    settings = dict(PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                    GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0",
                    GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    settings.update(env or {})
    try:
        result = subprocess.run(
            ["/usr/bin/git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "-c", "protocol.allow=never", "-c", "commit.gpgSign=false", "-c", "submodule.recurse=false",
             "-c", "maintenance.auto=false", "-c", "merge.autoStash=false", "-c", "rerere.enabled=false",
             "-c", "core.fileMode=true", "-c", "core.untrackedCache=false", *args],
            cwd=root, env=settings, input=stdin if stdin is not None else b"",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        if not check:
            return None
        raise SessionError("Git is unavailable or took too long.") from None
    if result.returncode:
        if not check:
            return None
        raise SessionError(f"Git could not complete {args[0]}. Check the checkout and retry.")
    return result.stdout


def revision(root, *args):
    value = git(root, *args, check=False)
    return os.fsdecode(value.removesuffix(b"\n")) if value else None


def checkout_root(workspace):
    top = revision(workspace, "rev-parse", "--show-toplevel")
    if top and workspace.is_relative_to(Path(top).resolve()):
        return Path(top).resolve()
    return workspace


def _git_dir(checkout, flag):
    directory = revision(checkout, "rev-parse", "--path-format=absolute", flag)
    return Path(directory).resolve() if directory else None


def project_identity(checkout):
    return identity(_git_dir(checkout, "--git-common-dir") or checkout)


def branch(checkout):
    ref = revision(checkout, "symbolic-ref", "-q", "HEAD")
    return ref.removeprefix("refs/heads/") if ref and ref.startswith("refs/heads/") else None


def head(checkout):
    return revision(checkout, "rev-parse", "--verify", "HEAD^{commit}")


def check_drivers(checkout):
    # Git attributes in a repository can select outside commands defined in
    # local config. Refuse these repositories before materializing content.
    drivers = git(checkout, "config", "--name-only", "--list")
    if any(name.startswith((b"filter.", b"merge.")) and name.endswith(
            (b".clean", b".smudge", b".process", b".driver")) for name in drivers.lower().splitlines()):
        raise SessionError("Parallel sessions cannot use custom Git filters or merge drivers.")


def validate_workspace(data):
    if (not data.workspace.is_absolute() or not data.workspace.is_dir()
            or data.workspace.resolve() != data.workspace or identity(data.workspace) != data.identity):
        raise SessionError("The saved workspace is unavailable.")
    if data.checkout is None:
        return
    if (checkout_root(data.workspace) != data.checkout or identity(data.checkout) != data.checkout_identity
            or project_identity(data.checkout) != data.project_identity):
        raise SessionError("The saved checkout is unavailable.")
    if data.checkout != data.original_checkout:
        parent = data.original_checkout
        if (not parent or not parent.is_dir() or parent.resolve() != parent
                or identity(parent) != data.original_identity or project_identity(parent) != data.project_identity
                or data.original_workspace != parent / data.workspace.relative_to(data.checkout)
                or not data.original_workspace.is_dir() or data.original_workspace.resolve() != data.original_workspace
                or identity(data.original_workspace) != data.original_workspace_identity
                or branch(data.checkout) != data.branch):
            raise SessionError("The saved worktree or its original project is unavailable.")


class Lease:
    """Hold an advisory lock on the directory itself, independent of XDG paths."""

    def __init__(self, stack, directory):
        self.fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        stack.callback(os.close, self.fd)

    def acquire(self):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def release(self):
        fcntl.flock(self.fd, fcntl.LOCK_UN)


def activity_lease(stack, checkout):
    # Each worktree has a distinct admin directory. This lease spans each
    # turn or integration separately from ownership of the live chat.
    admin = _git_dir(checkout, "--absolute-git-dir")
    return Lease(stack, admin) if admin else None


def _remove_unused(parent, path, name, base):
    if path.exists():
        if (branch(path) != name or head(path) != base
                or git(path, "status", "--porcelain", "--ignored", "-uall", check=False) != b""):
            return
        git(parent, "worktree", "remove", "--", str(path))
    git(parent, "update-ref", "-d", "refs/heads/" + name, base)


def _describe(data):
    root = checkout_root(data.workspace)
    data.original_workspace = data.workspace
    data.original_workspace_identity = data.identity
    data.checkout = data.original_checkout = root
    data.checkout_identity = data.original_identity = identity(root)
    data.project_identity = project_identity(root)
    data.parent_branch = data.branch = branch(root)
    data.base_commit = head(root)


@contextmanager
def reserve(data, session_id, *, parallel=False):
    """Use a linked tree only for a new chat contending for a live checkout."""
    from . import session_store as store

    if data.checkout is None:
        _describe(data)
    parent = data.checkout
    created = False
    with ExitStack() as stack:
        owner = Lease(stack, parent)
        if not owner.acquire():
            if not parallel:
                raise SessionError("This checkout is already open. Close the other session before resuming it.")
            if not data.parent_branch or not data.base_commit:
                raise SessionError("Parallel sessions need a Git branch with a commit. Finish the other session first.")
            check_drivers(parent)
            child = store.directory().resolve() / f"worktree-{session_id}"
            if child.is_relative_to(parent) or child.exists() or child.is_symlink():
                raise SessionError("Choose session storage outside the original checkout.")
            name = f"cipher/{session_id}"
            selected = child / data.workspace.relative_to(parent)
            created = True
        try:
            if created:
                git(parent, "worktree", "add", "--no-track", "-b", name, "--", str(child), data.base_commit)
                if not selected.is_dir() or selected.resolve() != selected:
                    raise SessionError("The selected directory does not exist in the committed Git tree.")
                owner = Lease(stack, child)
                if not owner.acquire():
                    raise SessionError("The new checkout is already in use.")
                data.workspace, data.identity = selected, identity(selected)
                data.checkout, data.checkout_identity = child, identity(child)
                data.branch, data.integration = name, "pending"
            validate_workspace(data)
            activity = activity_lease(stack, data.checkout)
            if activity and not activity.acquire():
                raise SessionError("The checkout is being updated. Retry after the merge finishes.")
            yield activity
        finally:
            # Opening and abandoning a chat must not leak an unused branch.
            # Retain any changes, even when the first snapshot failed.
            if created and not store.exists(session_id):
                with suppress(OSError, SessionError):
                    _remove_unused(parent, child, name, data.base_commit)
