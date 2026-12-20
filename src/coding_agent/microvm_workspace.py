"""Collect workspace files and validate the manifest exchanged with a MicroVM."""

from __future__ import annotations

import base64
import binascii
import os
import stat
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Literal, TypedDict


MAX_WORKSPACE_BYTES = 48 * 1024 * 1024
MAX_WORKSPACE_FILES = 50_000
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_EXCLUDED_NAMES = frozenset({
    ".aws", ".azure", ".bash_history", ".docker", ".env", ".envrc", ".git", ".git-credentials",
    ".gitconfig", ".gnupg", ".kube", ".netrc", ".npmrc", ".pypirc", ".python_history", ".s3cfg",
    ".ssh", ".terraform", ".venv", ".zsh_history", "__pycache__", "_netrc", "node_modules",
    "credentials.json", "id_dsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519", "id_ed25519_sk", "id_rsa",
    "secrets.json", "service-account.json", "service_account.json",
})
_KEY_SUFFIXES = (".key", ".p8", ".p12", ".pem", ".pfx", ".tfstate", ".tfstate.backup")
_PRIVATE_PATHS = (
    ".cipher/roles", ".codex/auth.json", ".config/cipher", ".config/gcloud", ".config/gh",
    ".config/git/credentials", ".config/glab-cli", ".config/rclone", ".local/share/keyrings",
    ".local/state/cipher", ".cargo/credentials", ".cargo/credentials.toml", ".m2/settings.xml",
)


class WorkspaceError(ValueError):
    """The workspace could not be copied or changed safely."""


class WorkspaceFile(TypedDict):
    path: str
    kind: Literal["file", "symlink"]
    mode: int
    data: str


@dataclass(frozen=True)
class FileEntry:
    kind: Literal["file", "symlink"]
    mode: int
    data: bytes

    def wire(self, path: str) -> WorkspaceFile:
        return {"path": path, "kind": self.kind, "mode": self.mode, "data": base64.b64encode(self.data).decode("ascii")}


def path_parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    if "\\" in path or "\x00" in path or any(part in ("", ".", "..") for part in parts):
        raise WorkspaceError("Use relative workspace paths without empty or parent segments.")
    return parts


def managed_memory(parts: tuple[str, ...]) -> bool:
    return any(parent == ".cipher" and child == "memory" for parent, child in pairwise(map(str.lower, parts)))


def exportable(parts: tuple[str, ...]) -> bool:
    if managed_memory(parts):
        return False
    lowered = tuple(map(str.lower, parts))
    for part in lowered:
        if part in _EXCLUDED_NAMES or (part.startswith(".env.") and part != ".env.example"):
            return False
        if part.endswith(_KEY_SUFFIXES):
            return False
    # Check complete path components, including ancestors of a supplied file.
    path = "/" + "/".join(lowered) + "/"
    return not any(f"/{private}/" in path for private in _PRIVATE_PATHS)


def symlink_target(parts: tuple[str, ...], data: bytes) -> str:
    target = os.fsdecode(data)
    if not target or target.startswith("/") or "\\" in target or "\x00" in target:
        raise WorkspaceError("A workspace symlink must point to a relative path inside the workspace.")
    destination = list(parts[:-1])
    for part in target.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not destination:
                raise WorkspaceError("A workspace symlink cannot point outside the workspace.")
            destination.pop()
        else:
            destination.append(part)
    if not exportable(tuple(destination)):
        raise WorkspaceError("A workspace symlink cannot point to an excluded path.")
    return target


def decode_manifest(files: Sequence[object]) -> dict[str, FileEntry]:
    if len(files) > MAX_WORKSPACE_FILES:
        raise WorkspaceError("The workspace has too many files.")
    entries: dict[str, FileEntry] = {}
    total = 0
    for item in files:
        if not isinstance(item, dict):
            raise WorkspaceError("Invalid workspace file entry.")
        path, kind, mode, encoded = (item.get(field) for field in ("path", "kind", "mode", "data"))
        if not isinstance(path, str) or not isinstance(encoded, str):
            raise WorkspaceError("Invalid workspace file entry.")
        parts = path_parts(path)
        if path in entries or not exportable(parts):
            raise WorkspaceError(f"Duplicate or excluded workspace path {path!r}.")
        if not isinstance(mode, int) or not (
            (kind == "file" and mode in (0o644, 0o755)) or (kind == "symlink" and mode == 0o777)
        ):
            raise WorkspaceError(f"Invalid workspace file type or mode for {path!r}.")
        if len(encoded) > (MAX_WORKSPACE_BYTES + 2) // 3 * 4:
            raise WorkspaceError("The workspace exceeds the upload size limit.")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as error:
            raise WorkspaceError(f"Invalid workspace file data for {path!r}.") from error
        total += len(data)
        if total > MAX_WORKSPACE_BYTES:
            raise WorkspaceError("The workspace exceeds the upload size limit.")
        if kind == "symlink":
            symlink_target(parts, data)
        entries[path] = FileEntry(kind, mode, data)
    for path in entries:
        parts = path_parts(path)
        if any("/".join(parts[:length]) in entries for length in range(1, len(parts))):
            raise WorkspaceError(f"Workspace path {path!r} crosses another file or symlink.")
    return entries


@contextmanager
def open_parent(
    root: int, parts: tuple[str, ...], *, created: list[tuple[str, ...]] | None = None,
    owner: tuple[int, int] | None = None,
) -> Iterator[int]:
    """Open parent directories without traversing any symlink."""
    directory = os.dup(root)
    try:
        for index, part in enumerate(parts[:-1]):
            try:
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory)
            except FileNotFoundError:
                if created is None:
                    raise
                try:
                    os.mkdir(part, dir_fd=directory)
                except FileExistsError:
                    pass
                else:
                    created.append(parts[:index + 1])
                    if owner:
                        os.chown(part, *owner, dir_fd=directory, follow_symlinks=False)
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


def read_entry(
    parent: int, name: str, *, limit: int = MAX_WORKSPACE_BYTES, prefix_only: bool = False,
) -> FileEntry | None:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return FileEntry("symlink", 0o777, os.fsencode(os.readlink(name, dir_fd=parent)))
    if not stat.S_ISREG(info.st_mode):
        raise WorkspaceError(f"Workspace entry {name!r} is not a regular file or symlink.")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
            raise WorkspaceError(f"Workspace file {name!r} changed while being read.")
        if opened.st_nlink != 1:
            raise WorkspaceError(f"Cannot export hard-linked file {name!r}.")
        if not prefix_only and opened.st_size > limit:
            raise WorkspaceError("The workspace exceeds the upload size limit.")
        data = stream.read(limit if prefix_only else limit + 1)
        final = os.fstat(stream.fileno())
        if len(data) > limit:
            raise WorkspaceError("The workspace exceeds the upload size limit.")
        if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
            final.st_size, final.st_mtime_ns, final.st_ctime_ns,
        ):
            raise WorkspaceError(f"Workspace file {name!r} changed while being read.")
        return FileEntry("file", 0o755 if opened.st_mode & stat.S_IXUSR else 0o644, data)


def _git_paths(root: Path) -> list[str] | None:
    env = {key: os.environ[key] for key in ("HOME", "XDG_CONFIG_HOME") if key in os.environ}
    env.update(LC_ALL="C", PATH=os.defpath, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(
            ["/usr/bin/git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "-c", "protocol.allow=never", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "."],
            cwd=root, env=env, capture_output=True, timeout=30,
        )
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired as error:
        raise WorkspaceError("Listing the Git workspace timed out.") from error
    if result.returncode:
        if b"not a git repository" in result.stderr:
            return None
        raise WorkspaceError("Git could not list the workspace files.")
    return [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]


def _walk_paths(root: Path) -> Iterator[str]:
    for directory, folders, filenames in os.walk(root, followlinks=False):
        relative = Path(directory).relative_to(root)
        for name in folders[:]:
            path = relative / name
            if not exportable(path.parts):
                folders.remove(name)
            elif (root / path).is_symlink():
                folders.remove(name)
                yield path.as_posix()
        for name in filenames:
            path = relative / name
            if exportable(path.parts):
                yield path.as_posix()


def collect_workspace(root: Path) -> list[WorkspaceFile]:
    root = root.resolve(strict=True)
    git_paths = _git_paths(root)
    paths = git_paths if git_paths is not None else _walk_paths(root)
    entries: dict[str, FileEntry] = {}
    total = 0
    root_fd = os.open(root, _DIRECTORY_FLAGS)
    try:
        for path in paths:
            parts = path_parts(path)
            if path in entries or not exportable(parts):
                continue
            try:
                with open_parent(root_fd, parts) as parent:
                    info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                    if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                        continue
                    if info.st_nlink != 1:
                        continue
                    entry = read_entry(parent, parts[-1], limit=MAX_WORKSPACE_BYTES - total)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as error:
                raise WorkspaceError(f"Could not read workspace path {path!r}.") from error
            if entry is None:
                continue
            if entry.kind == "symlink":
                try:
                    target = symlink_target(parts, entry.data)
                    resolved = ((root / path).parent / target).resolve()
                    if not resolved.is_relative_to(root) or not exportable(resolved.relative_to(root).parts):
                        continue
                except (WorkspaceError, OSError, RuntimeError):
                    continue
            entries[path] = entry
            total += len(entry.data)
            if total > MAX_WORKSPACE_BYTES or len(entries) > MAX_WORKSPACE_FILES:
                raise WorkspaceError("The workspace exceeds the upload size or file count limit.")
    finally:
        os.close(root_fd)
    return [entries[path].wire(path) for path in sorted(entries)]
