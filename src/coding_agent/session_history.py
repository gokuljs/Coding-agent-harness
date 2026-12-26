"""Read the private chat list without loading the agent or model SDKs."""

import json
import sys
from pathlib import Path
from typing import Literal

from .session_store import summaries as list_sessions
from .worktrees import Workspace


class Summary(Workspace):
    version: Literal[1] = 1
    execution: Literal["local", "microvm"]
    provider: str
    model: str
    title: str | None = None


if __name__ == "__main__":
    workspace, = sys.argv[1:]
    print(json.dumps({"type": "sessions", "items": list_sessions(Path(workspace), include_titles=True)}))
