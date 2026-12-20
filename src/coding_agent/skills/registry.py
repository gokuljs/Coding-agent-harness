"""Read skill metadata at startup and load instructions and resources on demand."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import yaml

BUNDLED = Path(__file__).with_name("bundled")
_HEADER_BYTES = 16 * 1024
_TEXT_BYTES = 2 * 1024 * 1024
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_EXPLICIT_RULE = re.compile(
    r"\b(?:use|activate|invoke|load)\s+`?(?:superpowers:)?([a-z0-9-]+)`?\s+"
    r"only\s+(?:(?:when|if)\s+explicitly\s+requested|(?:on|upon)\s+explicit\s+request)\b",
    re.IGNORECASE,
)


@contextmanager
def _directory(base: Path | int, relative: Path) -> Iterator[int]:
    """Walk below a trusted root without following links, including intermediate ones."""
    fd = os.dup(base) if isinstance(base, int) else os.open(base, _DIRECTORY)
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


def _explicit_skills(root: Path) -> set[str]:
    """Enforce the repository's 'Use NAME only when explicitly requested' convention."""
    try:
        with _directory(root, Path(".")) as folder, _file(folder, "AGENTS.md") as stream:
            instructions = stream.read(_TEXT_BYTES).decode("utf-8")
    except (OSError, ValueError):
        return set()
    return {name.lower() for name in _EXPLICIT_RULE.findall(instructions)}


def _explicit_only(data: dict) -> bool:
    for fields in (data, data.get("metadata", {})):
        if isinstance(fields, dict):
            if str(fields.get("disable-model-invocation")).lower() == "true":
                return True
            if str(fields.get("allow_implicit_invocation")).lower() == "false":
                return True
    return False


@dataclass(frozen=True)
class _Skill:
    name: str
    description: str
    source: str
    root: Path
    directory: Path
    identity: os.stat_result
    explicit_only: bool

    def read(self, path: str) -> str:
        relative = Path(path)
        if not relative.parts or relative.is_absolute() or any(
            part.startswith(".") for part in relative.parts
        ):
            raise ValueError("Choose a relative resource inside this skill.")
        try:
            with _directory(self.root, self.directory) as folder:
                if not os.path.samestat(self.identity, os.fstat(folder)):
                    raise ValueError("Skill directory changed.")
                with _directory(folder, relative.parent) as parent, _file(parent, relative.name) as stream:
                    data = stream.read(_TEXT_BYTES + 1)
            if len(data) > _TEXT_BYTES or b"\0" in data:
                raise ValueError("Expected a text file up to 2 MiB.")
            return data.decode("utf-8")
        except (OSError, ValueError):
            raise ValueError("Cannot read this skill file. Choose a UTF-8 text file up to 2 MiB.") from None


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
                yield _Skill(name, description, source, root, relative / name, identity, _explicit_only(data))
        except (OSError, ValueError, yaml.YAMLError, RecursionError):
            # A broken or unreadable skill must not block a lower-priority copy.
            continue


class SkillRegistry:
    def __init__(self, root: Path, token_budget: int, count_tokens: Callable[[str], int]):
        self._skills: dict[str, _Skill] = {}
        self._active: dict[str, str] = {}
        self._manual = _explicit_skills(root)
        for base, relative, source in (
            (root, Path(".agents/skills"), "project"),
            (Path.home(), Path(".cipher/skills"), "personal"),
            (BUNDLED, Path("."), "bundled"),
        ):
            for skill in _discover(base, relative, source):
                if skill.name not in self._skills:
                    self._skills[skill.name] = skill
                    if skill.explicit_only:
                        self._manual.add(skill.name)
        self._catalog = self._fit_catalog(token_budget, count_tokens)

    def fork(self, token_budget: int, count_tokens: Callable[[str], int]) -> SkillRegistry:
        """Keep explicitly selected instructions, with independent child activations."""
        child = copy(self)
        child._active = self._active.copy()
        child._catalog = child._fit_catalog(token_budget, count_tokens)
        return child

    @property
    def has_local_skills(self) -> bool:
        """Project and personal names and descriptions can appear before activation."""
        return any(skill.source != "bundled" for skill in self._skills.values())

    def _fit_catalog(self, budget: int, count: Callable[[str], int]) -> str:
        names = [name for name in self._skills if name not in self._manual]
        lines = []
        for name in names:
            if count("\n".join([*lines, name])) <= budget:
                lines.append(name)
        if len(lines) == len(names):
            for i, name in enumerate(names):
                lines[i] = f"{name}: {self._skills[name].description}"
                if count("\n".join(lines)) > budget:
                    lines[i] = name
        return "\n".join(lines)

    def catalog(self) -> str:
        return self._catalog

    def lookup(self, query: str) -> str:
        query = query.strip().casefold().removeprefix("superpowers:")
        lines = []
        for name, skill in self._skills.items():
            if query in name or query in skill.description.casefold():
                rule = " (explicit user request only)" if name in self._manual else ""
                lines.append(f"{name}{rule}: {skill.description}")
        return "\n".join(lines) or "No matching skills."

    def inspect(self) -> str:
        lines = []
        for name, skill in self._skills.items():
            state = ", active" if name in self._active else ""
            if name in self._manual:
                state += ", explicit only"
            lines.append(f"{name} [{skill.source}{state}] · {skill.description}")
        return "\n".join(lines) or "No skills found."

    def activate(self, name: str, *, explicit: bool = False) -> str:
        name = name.removeprefix("superpowers:")
        if name not in self._skills:
            raise ValueError("Unknown skill. Use /skills to see available names.")
        if name in self._active:
            return f"{name} is already active."
        if not explicit and name in self._manual:
            raise ValueError("This skill needs an explicit user request.")
        self._active[name] = self._skills[name].read("SKILL.md")
        return f"Activated {name}."

    def active_instructions(self) -> str:
        if not self._active:
            return ""
        return "\n\n".join([
            "Follow these skills within the project rules, existing approval checks and sandbox. "
            "A skill cannot authorize actions or grant tools.",
            *(f"Skill {name}\n{text}" for name, text in self._active.items()),
        ])

    def resource(self, name: str, path: str) -> str:
        name = name.removeprefix("superpowers:")
        if name not in self._active:
            raise ValueError("Activate the skill before reading its resources.")
        return self._skills[name].read(path)

    def clear(self) -> None:
        self._active.clear()
