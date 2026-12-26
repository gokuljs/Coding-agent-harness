"""Reset local Cipher data without traversing projects or linked checkouts."""

import fcntl
import os
import pwd
import re
import sqlite3
import stat
from contextlib import ExitStack, closing
from pathlib import Path

from . import session_store, settings
from .feedback.permissions import TrustStore
from .workspace_identity import SessionError

_ID = r"[0-9a-f]{32}"
_HASH = r"[0-9a-f]{64}"
_DATABASE = r"history\.sqlite3(?:-wal|-shm|-journal)?"
_STORE = rf"{_DATABASE}|(?:{_ID}|publish-[0-9]+-[0-9]+)\.lock"


def _guard(folder: Path, workspace: Path) -> None:
    try:
        canonical = folder.resolve()
    except RuntimeError:
        raise SessionError("Cipher storage contains a symlink loop.") from None
    if (not folder.is_absolute() or canonical != folder or folder.is_relative_to(workspace.resolve())
            or any((p / ".git").exists() for p in (folder, *folder.parents))):
        raise SessionError("Keep Cipher data outside projects in an absolute directory without symlinks.")


def _state(workspace: Path) -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "cipher"
    _guard(state / "store", workspace)
    return state


def _targets(folder: Path, pattern: str, workspace: Path, stack: ExitStack):
    """Pin directories and check all candidates before removing even the first one."""
    _guard(folder, workspace)
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise SessionError("Cipher cannot reset a shared storage directory.")
    for name in os.listdir(fd):
        if not re.fullmatch(pattern, name):
            continue
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise SessionError("Cipher cannot reset linked, shared or non-regular files.")
        if name.endswith(".lock"):
            lock = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SessionError("Close all active Cipher sessions before resetting.") from None
            finally:
                os.close(lock)
        yield fd, name, info


def _account_home() -> bool:
    return Path.home().resolve() == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def _reset(workspace: Path, *, legacy_only: bool) -> None:
    state = _state(workspace)
    with session_store.lifecycle(reset=True, profile=not legacy_only, workspace=workspace), ExitStack() as stack:
        targets = list(_targets(state / "sessions", rf"{_ID}\.(?:json|lock)", workspace, stack))
        if not legacy_only:
            targets.extend(_targets(state / "store", _STORE, workspace, stack))
            targets.extend(_targets(state / "recordings", rf"{_ID}\.(?:json|partial)", workspace, stack))
            trust = TrustStore().directory
            if _account_home() and trust.is_dir():
                _guard(trust, workspace)
                for folder in trust.iterdir():
                    if re.fullmatch(_HASH, folder.name):
                        targets.extend(_targets(folder, _HASH, workspace, stack))
            config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "cipher"
            _guard(config, workspace)
            targets.extend(_targets(config, rf"uploads-{_HASH}\.(?:json|lock)", workspace, stack))
            settings.reset_profile(workspace)
        for fd, name, expected in targets:
            current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if current.st_nlink != 1 or not os.path.samestat(current, expected):
                raise SessionError("A Cipher file changed during reset. Close Cipher and retry.")
            os.unlink(name, dir_fd=fd)


def reset_all(workspace: Path) -> None:
    _reset(workspace, legacy_only=False)


def clean_legacy(workspace: Path) -> None:
    _reset(workspace, legacy_only=True)


def reset_warning(workspace: Path) -> str:
    """Count pending sessions without loading transcripts or creating a new database."""
    store = _state(workspace) / "store"
    count = 0
    with ExitStack() as stack:
        names = {name for _, name, _ in _targets(store, _DATABASE, workspace, stack)}
        if "history.sqlite3" in names:
            uri = (store / "history.sqlite3").as_uri() + "?mode=ro"
            try:
                with session_store.lifecycle(), closing(sqlite3.connect(uri, uri=True)) as db:
                    query = "SELECT id FROM chats WHERE integration IN ('pending','blocked','waiting','denied')"
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending'").fetchone():
                        query += " UNION SELECT session_id FROM pending"
                    count, = db.execute(f"SELECT count(*) FROM ({query})").fetchone()
            except sqlite3.Error:
                count = None
    warning = ("Could not count pending changes." if count is None else
               f"Pending changes in {count} chat{'s' if count != 1 else ''}.")
    trust = ("Reset also clears account verification trust." if _account_home() else
             "Account verification trust stays in place under an alternate HOME.")
    return (
        f"{warning} Unapplied edits will be lost. "
        "Reset removes all local chats, old JSON chats, default recordings, settings, saved keys, "
        f"and upload permissions. {trust} Project files, Git worktrees and branches, skills, "
        "custom recordings, Terraform state, shell credentials and AWS resources stay in place."
    )
