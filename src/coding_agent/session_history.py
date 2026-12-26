"""Read the private chat list without loading the agent or model SDKs."""

import json
import sys
from pathlib import Path

from .session_store import preview, summaries as list_sessions


if __name__ == "__main__":
    workspace, *page = sys.argv[1:]
    if len(page) == 2 and page[0] == "--preview":
        print(json.dumps({"messages": preview(Path(workspace), page[1])}))
    else:
        limit, offset = map(int, page) if page else (None, 0)
        items = list_sessions(Path(workspace), include_titles=True, limit=limit, offset=offset)
        print(json.dumps({"type": "sessions", "items": items}))
