"""Read project guidance and approved memories from one selected workspace."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ..microvm_workspace import FileEntry, open_parent, read_entry
from ..trace_payloads import _mask_text
from .extraction import Suggestion, prompt_and_exclusions, redact, suggestions


_DIRECTORY = (".cipher", "memory")
_INDEX = "MEMORY.md"
_TOPIC_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}\.md")
_MAX_FILE_BYTES = 2 * 1024 * 1024


class ProjectMemory:
    def __init__(self, root: Path, token_budget: int, count_tokens: Callable[[str], int]) -> None:
        self.root = root.resolve(strict=True)
        self._identity = self.root.stat()
        self.token_budget = min(2000, max(0, token_budget))
        self._count_tokens = count_tokens
        self._pending: dict[tuple[str, str], Suggestion] = {}
        self.last_review = ""

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def discard(self) -> None:
        self._pending.clear()

    async def extract(self, transcript: str, generate: Callable[[str], Awaitable[str]]) -> None:
        try:
            prompt, excluded = prompt_and_exclusions(transcript)
            proposed = suggestions(await generate(prompt), excluded)
        except Exception:
            # Provider exceptions and malformed responses can contain private text.
            raise ValueError("Could not extract project memories.") from None
        for item in proposed:
            self._pending.pop(item.identity, None)
            if not any(previous.text == item.text for previous in self._pending.values()):
                self._pending[item.identity] = item

    @contextmanager
    def _project(self) -> Iterator[int]:
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(self._identity, os.fstat(fd)):
                raise ValueError("The selected project has changed.")
            yield fd
        finally:
            os.close(fd)

    def _read(self, *parts: str) -> FileEntry | None:
        with self._project() as project:
            try:
                with open_parent(project, parts) as parent:
                    entry = read_entry(parent, parts[-1], limit=_MAX_FILE_BYTES)
            except FileNotFoundError:
                return None
        if entry and (entry.kind != "file" or b"\0" in entry.data):
            raise ValueError("Expected a regular Markdown file.")
        return entry

    def _text(self, *parts: str) -> str:
        entry = self._read(*parts)
        if entry is None:
            raise ValueError("File not found.")
        text = entry.data.decode("utf-8")
        text = _mask_text(text) if parts == ("AGENTS.md",) else redact(text)
        return "".join(c for c in text if c.isprintable() or c in "\n\r\t")

    def instructions(self) -> str:
        try:
            return self._text("AGENTS.md")
        except (OSError, ValueError):
            return ""

    def index(self) -> str:
        """Fit the first request without modifying the complete on-disk index."""
        try:
            text = self.read_topic(_INDEX)
        except ValueError:
            return ""
        prefix = text.encode("utf-8")[:25_000].decode("utf-8", errors="ignore")
        prefix = "".join(prefix.splitlines(keepends=True)[:200])
        if self._count_tokens(prefix) <= self.token_budget:
            return prefix
        low, high = 0, len(prefix)
        while low < high:
            mid = (low + high + 1) // 2
            if self._count_tokens(prefix[:mid]) <= self.token_budget:
                low = mid
            else:
                high = mid - 1
        return prefix[:low]

    def read_topic(self, name: str) -> str:
        filename = name if name.endswith(".md") else f"{name}.md"
        if not _TOPIC_FILE.fullmatch(filename):
            raise ValueError("Use a Markdown filename in the project memory folder.")
        try:
            return self._text(*_DIRECTORY, filename)
        except (OSError, ValueError):
            raise ValueError("The project memory file is unavailable.") from None

    def inspect(self) -> str:
        try:
            with self._project() as project, open_parent(project, (*_DIRECTORY, _INDEX)) as parent:
                topics = sorted(
                    name for name in os.listdir(parent)
                    if _TOPIC_FILE.fullmatch(name) and name != _INDEX
                    and stat.S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
                )
        except FileNotFoundError:
            return "No saved project memories."
        except (OSError, ValueError):
            return "Project memory is unavailable."
        try:
            text = self.read_topic(_INDEX)
        except ValueError:
            text = ""
        if not text and not topics:
            return "No saved project memories."
        sections = [".cipher/memory/"]
        if text:
            sections.append(f"{_INDEX}\n{text.rstrip()}")
        if topics:
            sections.append("Topics\n" + "\n".join(topics))
        return "\n\n".join(sections)
