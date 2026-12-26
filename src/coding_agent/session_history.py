"""Read the private conversation list without starting the agent or loading model SDKs."""

import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from .conversation_titles import conversation_title, short_title
from .worktrees import SessionError, Workspace, identity


class Summary(Workspace):
    version: Literal[1] = 1
    execution: Literal["local", "microvm"]
    provider: str
    model: str
    title: str | None = None


def _folder(workspace=None):
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    if not state.is_absolute():
        raise SessionError("Use an absolute XDG_STATE_HOME directory.")
    folder = state / "cipher" / "sessions"
    if workspace is not None and folder.resolve().is_relative_to(workspace):
        raise SessionError("Keep Cipher session storage outside the selected workspace.")
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SessionError("The Cipher sessions directory must be private.")
    return folder


def _read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SessionError("The saved session must be a private file.")
        return stream.read(), info.st_mtime


# Old snapshots lack a title. Read only the fields needed to identify user
# prompts here. Resuming a chat still requires full Snapshot validation.
class _Part(BaseModel):
    part_kind: str
    content: object = None


class _Message(BaseModel):
    kind: Literal["request", "response"]
    parts: list[_Part]


class _LegacyTranscript(BaseModel):
    messages: list[_Message]


def _sidebar_title(data: Summary, raw: bytes) -> str:
    if data.title is not None:
        return short_title(data.title)
    try:
        legacy = _LegacyTranscript.model_validate_json(raw)
    except ValueError:
        return ""
    return conversation_title(
        part.content for message in legacy.messages if message.kind == "request"
        for part in message.parts if part.part_kind == "user-prompt"
    )


def list_sessions(workspace: Path | None = None, *, include_titles: bool = False) -> list[dict]:
    """List metadata. Only the local sidebar for a matching workspace requests private titles."""
    selected = Path(workspace).resolve() if workspace is not None else None
    if include_titles and selected is None:
        raise SessionError("Choose a workspace to list conversation titles.")
    selected_identity = identity(selected) if include_titles else None
    rows = []
    for path in _folder(selected).glob("*.json"):
        if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
            continue
        try:
            raw, updated = _read(path)
            data = Summary.model_validate_json(raw)
        except (OSError, ValueError):
            continue
        original = data.original_workspace or data.workspace
        if selected is not None and selected not in (data.workspace, original):
            continue
        row = dict(id=path.stem, workspace=str(data.workspace), original_workspace=str(original),
                   execution=data.execution, provider=data.provider, model=data.model,
                   integration=data.integration, updated_at=updated)
        expected = data.identity if selected == data.workspace else data.original_workspace_identity
        if include_titles and selected_identity == expected:
            row["title"] = _sidebar_title(data, raw)
        rows.append(row)
    return sorted(rows, key=lambda row: row["updated_at"], reverse=True)


if __name__ == "__main__":
    workspace, = sys.argv[1:]
    print(json.dumps({"type": "sessions", "items": list_sessions(Path(workspace), include_titles=True)}))
