"""Read the welcome screen's Git panel without starting or reserving a session."""

import json
import sys
from pathlib import Path

from .session_diff import changes
from .sessions import Snapshot
from .worktrees import identity


def preview(folder):
    try:
        root = Path(folder).resolve(strict=True)
        checkout = Snapshot(workspace=root, identity=identity(root), execution="local", provider="", model="")
        return {"type": "changes", **changes(checkout)}
    except (OSError, ValueError, RuntimeError):
        return {"type": "changes", "files": [], "truncated": False, "error": True}


if __name__ == "__main__":
    print(json.dumps(preview(sys.argv[1])))
