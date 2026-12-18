"""Use upstream search results as pointers to the selected workspace's own files."""

import hashlib
import re
from pathlib import Path

from pydantic_ai.tools import ToolDefinition

from ..microvm_workspace import exportable, path_parts
from ..tools import WorkspaceTools, _limit_output

SEARCH = ToolDefinition(
    name="codebase_search",
    description="Search the approved local index for this workspace. Use read, grep or glob if unavailable.",
    parameters_json_schema={
        "type": "object",
        "properties": {"query": {"type": "string", "maxLength": 512}},
        "required": ["query"],
        "additionalProperties": False,
    },
    strict=False,
)

# SocratiCode 1.16.2 emits plain text. A linked-project result includes an
# additional [project] field and must never match a single-project header.
_HEADER = re.compile(
    r"^--- (.+?) \(lines ([0-9]+)-([0-9]+)\) \[[^\]\n]+\] score: [0-9.]+ ---$", re.MULTILINE
)


def verified_hits(text: str, tools: WorkspaceTools, hashes: dict[str, str]) -> str:
    first = re.fullmatch(r'Search results for ".*" \(([1-5]) matches\):', text.partition("\n")[0])
    hits = _HEADER.findall(text)
    if (not first or len(hits) != int(first[1])
            or "INDEX SNAPSHOT: File watching is disabled by SOCRATICODE_WATCHER=off." not in text):
        raise ValueError("No verifiable hits.")

    results = []
    for filename, start, end in hits:
        parts = path_parts(filename)
        if not filename.isprintable() or not exportable(parts) or parts[0].lower() == ".cipher":
            raise ValueError("Unsafe result.")
        data = tools._require_file(Path(*parts)).data
        if hashlib.sha256(data).hexdigest()[:16] != hashes.get(filename):
            raise ValueError("Stale result.")
        lines = tools._decode(data).split("\n")
        begin, last = int(start), int(end)
        if not 1 <= begin <= last <= len(lines):
            raise ValueError("Invalid line range.")
        last = min(last, begin + 19)
        results.append(f"{filename} (lines {begin}-{last})\n" + "\n".join(lines[begin - 1:last]))
    return _limit_output("\n\n".join(results))
