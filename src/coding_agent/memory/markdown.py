"""Build one reviewable change while preserving hand-written Markdown."""

from __future__ import annotations

from collections.abc import Callable

from ..microvm_patch import WorkspacePatch, build_memory_patch
from ..microvm_workspace import FileEntry
from .extraction import Suggestion, redact


DIRECTORY = (".cipher", "memory")
INDEX = "MEMORY.md"
MAX_FILE_BYTES = 2 * 1024 * 1024
_INLINE_CHARACTERS = 180


def _update(document: str, prefix: str, value: str) -> str:
    row = prefix + value + "\n"
    output = []
    replaced = False
    for line in document.splitlines(keepends=True):
        if line.casefold().startswith(prefix.casefold()):
            if not replaced:
                output.append(row)
                replaced = True
        else:
            output.append(line)
    if not replaced:
        if document and not document.endswith("\n"):
            output.append("\n")
        output.append(row)
    return "".join(output)


def proposal(item: Suggestion, read: Callable[..., FileEntry | None]) -> WorkspacePatch:
    before: dict[str, FileEntry] = {}
    after: dict[str, FileEntry] = {}

    def load(name: str) -> str:
        entry = read(*DIRECTORY, name)
        if entry is None:
            return ""
        before["/".join((*DIRECTORY, name))] = entry
        return entry.data.decode("utf-8")

    def update(name: str, document: str) -> None:
        path = "/".join((*DIRECTORY, name))
        data = document.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("Project memory file is too large.")
        after[path] = FileEntry("file", before[path].mode if path in before else 0o644, data)

    index = load(INDEX)
    topic = f"{item.topic}.md"
    prefix = f"- **{item.topic} / {item.key}** — "
    link = f"[Details]({topic})"
    linked = False
    for line in index.splitlines():
        if line.casefold() == (prefix + link).casefold():
            linked = True
        if line.removeprefix("- ") == item.text or line.endswith("** — " + item.text):
            return build_memory_patch(before, before)

    if linked or len(item.text) > _INLINE_CHARACTERS:
        details = load(topic)
        update(topic, _update(details, f"- **{item.key}** — ", item.text))
        update(INDEX, _update(index, prefix, link))
    else:
        update(INDEX, _update(index, prefix, item.text))
    patch = build_memory_patch(before, after)
    if not patch.empty and redact(patch.preview) != patch.preview:
        raise ValueError("A memory change would expose private credentials.")
    return patch
