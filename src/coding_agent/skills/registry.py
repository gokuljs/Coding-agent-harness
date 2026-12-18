"""Read skill metadata without loading instructions or executing skill files."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import yaml

BUNDLED = Path(__file__).with_name("bundled")
_HEADER_BYTES = 16 * 1024
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _directory(base: Path, relative: Path) -> Iterator[int]:
    """Walk below a trusted root without following links, including intermediate ones."""
    fd = os.open(base, _DIRECTORY)
    try:
        for part in relative.parts:
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _file(directory: int, name: str) -> Iterator[BinaryIO]:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular file.")
        yield stream


def _header(stream: BinaryIO) -> dict:
    if stream.readline(8).strip() != b"---":
        raise ValueError("Missing frontmatter.")
    raw = bytearray()
    while len(raw) < _HEADER_BYTES:
        line = stream.readline(_HEADER_BYTES - len(raw))
        if not line:
            break
        if line.rstrip() == b"---":
            data = yaml.safe_load(raw.decode("utf-8"))
            if isinstance(data, dict):
                return data
            break
        raw.extend(line)
    raise ValueError("Invalid skill frontmatter.")


@dataclass(frozen=True)
class _Skill:
    name: str
    description: str
    source: str
    root: Path
    directory: Path
    identity: os.stat_result


def _discover(root: Path, relative: Path, source: str) -> Iterator[_Skill]:
    try:
        with _directory(root, relative) as directory:
            names = sorted(os.listdir(directory))
    except OSError:
        return
    for name in names:
        if len(name) > 64 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            continue
        try:
            with _directory(root, relative / name) as folder, _file(folder, "SKILL.md") as stream:
                data = _header(stream)
                identity = os.fstat(folder)
            description = data.get("description")
            if data.get("name") != name or not isinstance(description, str):
                continue
            if not description.strip() or len(description) > 1024:
                continue
            description = " ".join(description.split())
            if description.isprintable():
                yield _Skill(name, description, source, root, relative / name, identity)
        except (OSError, ValueError, yaml.YAMLError, RecursionError):
            # A broken or unreadable skill must not block a lower-priority copy.
            continue


class SkillRegistry:
    def __init__(self, root: Path, token_budget: int, count_tokens: Callable[[str], int]):
        self._skills: dict[str, _Skill] = {}
        self._active: dict[str, str] = {}
        self._budget = token_budget
        self._count = count_tokens
        for base, relative, source in (
            (root, Path(".agents/skills"), "project"),
            (Path.home(), Path(".cipher/skills"), "personal"),
            (BUNDLED, Path("."), "bundled"),
        ):
            for skill in _discover(base, relative, source):
                self._skills.setdefault(skill.name, skill)

    def inspect(self) -> str:
        lines = []
        for name, skill in self._skills.items():
            state = ", active" if name in self._active else ""
            lines.append(f"{name} [{skill.source}{state}] · {skill.description}")
        return "\n".join(lines) or "No skills found."
