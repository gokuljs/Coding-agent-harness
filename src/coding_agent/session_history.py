"""Read the private chat list without loading the agent or model SDKs."""

import json
import sys
from pathlib import Path

from .session_store import summaries as list_sessions


if __name__ == "__main__":
    workspace, *page = sys.argv[1:]
    limit, offset = map(int, page) if page else (None, 0)
    items = list_sessions(Path(workspace), include_titles=True, limit=limit, offset=offset)
    print(json.dumps({"type": "sessions", "items": items}))
