"""Read project guidance and review memory suggestions in one workspace."""

from __future__ import annotations

import codecs
import json
import os
import re
import stat
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ..microvm_patch import WorkspacePatch
from ..microvm_workspace import FileEntry, open_parent, read_entry
from ..trace_payloads import _mask_text
from .corrections import temporary, verified_lessons
from .extraction import Suggestion, prompt_and_exclusions, redact, suggestions
from .markdown import DIRECTORY, INDEX, MAX_FILE_BYTES, proposal


_TOPIC_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}\.md")
_INDEX_BYTES = 25_000


class ProjectMemory:
    def __init__(self, root: Path, token_budget: int, count_tokens: Callable[[str], int]) -> None:
        self.root = root.resolve(strict=True)
        self._identity = self.root.stat()
        self.token_budget = min(2000, max(0, token_budget))
        self._count_tokens = count_tokens
        self._pending: dict[tuple[str, str], Suggestion] = {}
        self.last_review = ""
        self._dismissed: set[Suggestion] = set()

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
        self._queue(proposed)

    def propose(self, item: Suggestion) -> None:
        # Apply the same single-line, secret and transient filters as extraction.
        data = json.dumps([{"topic": item.topic, "key": item.key, "text": item.text}])
        if "**" not in item.key and len(item.key) <= 80:
            self._queue(suggestions(data, set()))

    def propose_lessons(self, history) -> None:
        for suggestion in verified_lessons(history):
            self.propose(suggestion)

    def _queue(self, proposed: list[Suggestion]) -> None:
        for item in proposed:
            if item in self._dismissed or temporary(item.text):
                continue
            self._pending.pop(item.identity, None)
            patch = self._proposal(item)
            if patch is not None and patch.empty:
                continue
            if not any(previous.text == item.text for previous in self._pending.values()):
                self._pending[item.identity] = item

    def _proposal(self, item: Suggestion) -> WorkspacePatch | None:
        try:
            return proposal(item, self._read)
        except (OSError, ValueError):
            # Preserve the suggestion for retry even when the current file is unavailable.
            return None

    async def review(self, decide: Callable[[str, str], Awaitable[str]]) -> bool:
        """Review each item separately. Interruptions leave the unfinished queue intact."""
        saved = discarded = 0
        outcomes: list[str] = []
        while self._pending:
            item = next(iter(self._pending.values()))
            key = item.key if len(item.key) <= 40 else item.key[:39] + "…"
            label = f"{item.topic} / {key}"
            patch = self._proposal(item)
            if patch is not None:
                if patch.empty:
                    del self._pending[item.identity]
                    continue
                decision = await decide("save_memory", patch.preview)
                if self._pending.get(item.identity) is not item:
                    break
                if decision == "approved":
                    try:
                        patch.apply(self.root, expected_root=self._identity)
                    except (OSError, ValueError):
                        patch = None
                    else:
                        saved += 1
                        outcomes.append(f"Saved {label}")
            if patch is None:
                decision = await decide(
                    "retry_save",
                    "\n".join([
                        f"Could not save {label} safely. Check .cipher/memory/ for changes.",
                        *outcomes,
                        "Retry to review a fresh diff, discard this suggestion or cancel to keep it pending.",
                    ]),
                )
                if self._pending.get(item.identity) is not item:
                    break
                if decision == "approved":
                    continue
            if decision not in ("approved", "denied"):
                break
            if decision == "denied":
                self._dismissed.add(item)
                discarded += 1
                outcomes.append(f"Discarded {label}")
            del self._pending[item.identity]
        self.last_review = f"Saved {saved} · Discarded {discarded} · Pending {self.pending_count}"
        return not self._pending

    @contextmanager
    def _project(self) -> Iterator[int]:
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(self._identity, os.fstat(fd)):
                raise ValueError("The selected project has changed.")
            yield fd
        finally:
            os.close(fd)

    def _read(self, *parts: str, startup: bool = False) -> FileEntry | None:
        with self._project() as project:
            try:
                with open_parent(project, parts) as parent:
                    entry = read_entry(
                        parent, parts[-1], limit=_INDEX_BYTES if startup else MAX_FILE_BYTES, prefix_only=startup,
                    )
            except FileNotFoundError:
                return None
        if entry and (entry.kind != "file" or b"\0" in entry.data):
            raise ValueError("Expected a regular Markdown file.")
        return entry

    def _text(self, *parts: str, startup: bool = False) -> str:
        entry = self._read(*parts, startup=startup)
        if entry is None:
            raise ValueError("File not found.")
        # A byte-limited prefix can end partway through a UTF-8 character.
        text = codecs.getincrementaldecoder("utf-8")().decode(entry.data, final=not startup)
        if startup:
            text = "".join(text.splitlines(keepends=True)[:200])
        try:
            text = _mask_text(text) if parts == ("AGENTS.md",) else redact(text)
        except RecursionError:
            raise ValueError("The file contains deeply nested data.") from None
        return "".join(c for c in text if c.isprintable() or c in "\n\r\t")

    def instructions(self) -> str:
        try:
            return self._text("AGENTS.md")
        except (OSError, ValueError):
            return ""

    def index(self) -> str:
        """Fit the first request without modifying the complete on-disk index."""
        try:
            text = self._text(*DIRECTORY, INDEX, startup=True)
        except (OSError, ValueError):
            return ""
        prefix = text.encode("utf-8")[:_INDEX_BYTES].decode("utf-8", errors="ignore")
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
            return self._text(*DIRECTORY, filename)
        except (OSError, ValueError):
            raise ValueError("The project memory file is unavailable.") from None

    def inspect(self) -> str:
        try:
            with self._project() as project, open_parent(project, (*DIRECTORY, INDEX)) as parent:
                topics = sorted(
                    name for name in os.listdir(parent)
                    if _TOPIC_FILE.fullmatch(name) and name != INDEX
                    and stat.S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
                )
        except FileNotFoundError:
            return "No saved project memories."
        except (OSError, ValueError):
            return "Project memory is unavailable."
        try:
            text = self.read_topic(INDEX)
        except ValueError:
            text = ""
        if not text and not topics:
            return "No saved project memories."
        sections = [".cipher/memory/"]
        if text:
            sections.append(f"{INDEX}\n{text.rstrip()}")
        if topics:
            sections.append("Topics\n" + "\n".join(topics))
        return "\n\n".join(sections)
