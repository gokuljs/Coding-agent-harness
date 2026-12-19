"""Observe shell writes, deletions and replacements without reading file contents."""

import os
from pathlib import Path

from .discovery import IGNORED

# Local files use stat metadata. Guest files use mode and a content digest
# because the mirror has fresh inodes and timestamps after every refresh.
Snapshot = dict[str, tuple[int, ...] | tuple[int, bytes]]


def snapshot(root: Path) -> Snapshot:
    files: Snapshot = {}
    for folder, dirs, names, directory in os.fwalk(root, follow_symlinks=False):
        dirs[:] = sorted(set(dirs) - IGNORED)
        prefix = Path(folder).relative_to(root)
        for name in names:
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            files[str(prefix / name)] = (
                info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            )
    return files


def difference(before: Snapshot, after: Snapshot) -> set[str]:
    return {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
