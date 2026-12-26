"""Read-only search of a validated guest snapshot when the runner cannot launch rg."""

import asyncio
import base64
from fnmatch import fnmatchcase
from io import BytesIO
from pathlib import PurePosixPath
from time import monotonic

from pydantic import ValidationError
from pydantic_core import SchemaError, SchemaValidator, core_schema

from .microvm_workspace import exportable
from .tools import MAX_TEXT_BYTES, PreparedTool, WorkspaceToolError, _limit_output, _Search


def _glob(path: str, pattern: list[str]) -> bool:
    # As with rg --glob, a pattern without a slash matches the basename at any depth.
    if len(pattern) == 1:
        return fnmatchcase(path.rpartition("/")[2], pattern[0])
    parts = path.split("/")
    positions: list[int] | range = [0]
    for part in pattern:
        if not positions:
            return False
        if part == "**":
            # All suffixes are reachable. Avoid backtracking through repeated ** segments.
            positions = range(positions[0], len(parts) + 1)
        else:
            positions = [i + 1 for i in positions if i < len(parts) and fnmatchcase(parts[i], part)]
    return len(parts) in positions


def _matches(files, scope, glob, regex):
    deadline = monotonic() + 10
    for item in files:
        if monotonic() > deadline:
            raise WorkspaceToolError("Search timed out. Narrow the search path or pattern.")
        path = item["path"]
        if scope and path != scope and not path.startswith(scope + "/"):
            continue
        if path == scope and (glob or item["kind"] != "file"):
            raise WorkspaceToolError("Choose a guest workspace directory.")
        if item["kind"] != "file":
            continue
        label = path.replace("\n", "\\n")
        if glob:
            if _glob(path, glob):
                yield label
            continue
        if len(item["data"]) > (MAX_TEXT_BYTES + 2) // 3 * 4:
            continue
        data = base64.b64decode(item["data"])
        if len(data) > MAX_TEXT_BYTES or b"\0" in data:
            continue
        for number, line in enumerate(BytesIO(data), 1):
            if monotonic() > deadline:
                raise WorkspaceToolError("Search timed out. Narrow the search path or pattern.")
            text = line.rstrip(b"\r\n").decode("utf-8", "replace")
            if regex.isinstance_python(text):
                yield f"{label}:{number}:{text[:500]}"


def prepare_search(name, arguments, snapshot_files) -> PreparedTool:
    try:
        args = _Search.model_validate(arguments)
    except ValidationError:
        raise WorkspaceToolError(f"Invalid {name} arguments.") from None
    path = PurePosixPath(args.path)
    if (path.is_absolute() or ".." in path.parts or "\\" in args.path or "\0" in args.path
            or not exportable(path.parts) or "\0" in args.pattern):
        raise WorkspaceToolError("Use a relative guest workspace path and a pattern without NUL characters.")
    scope = path.as_posix() if path.parts else ""
    glob = args.pattern.split("/") if name == "glob" else None
    if glob and (glob[0] == "" or ".." in glob):
        raise WorkspaceToolError("Use a workspace-relative glob pattern.")
    regex = None
    if not glob:
        # Use Pydantic's Rust regex engine so model-supplied expressions cannot backtrack.
        try:
            regex = SchemaValidator(core_schema.str_schema(pattern=args.pattern, regex_engine="rust-regex"))
        except SchemaError:
            raise WorkspaceToolError("Invalid or unsupported regular expression.") from None

    def search(files):
        results = []
        for match in _matches(files, scope, glob, regex):
            if len(results) == args.limit:
                results.append("[Search output truncated]")
                break
            results.append(match)
        return _limit_output("\n".join(results)) if results else "No matches."

    async def execute():
        return await asyncio.to_thread(search, await snapshot_files())

    return PreparedTool(None, execute)
