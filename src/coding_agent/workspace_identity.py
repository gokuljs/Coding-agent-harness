"""Folder identity shared by the UI history reader and session workers."""

from pathlib import Path

Identity = tuple[int, int]


class SessionError(ValueError):
    """A session or its workspace cannot be opened safely."""


def identity(path: Path) -> Identity:
    info = path.stat()
    return info.st_dev, info.st_ino
