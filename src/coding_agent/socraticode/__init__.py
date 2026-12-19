"""Optional, approval-gated access to an existing local SocratiCode snapshot."""

import asyncio
import json
from collections.abc import Mapping
from http.client import HTTPException
from pathlib import Path
from typing import Any

from pydantic_ai.tools import ToolDefinition

from ..tools import PreparedTool, WorkspaceToolError, WorkspaceTools
from .client import Server, connect
from .search import SEARCH, verified_hits
from .snapshot import check_snapshot, check_status

TIMEOUT = 15
_FALLBACK = "SocratiCode snapshot unavailable or unverified. Use read, grep or glob."


def definitions() -> list[ToolDefinition]:
    return [ToolDefinition(
        name="codebase_status",
        description="Check the selected project's existing local SocratiCode index after approval.",
        parameters_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
        strict=False,
    ), SEARCH]


def configure(tools: WorkspaceTools, settings: Mapping[str, str]):
    """Only the host environment may select a server. Never pass project .env settings."""
    if not isinstance(tools, WorkspaceTools) or settings.get("CIPHER_SOCRATICODE_ROOT") != str(tools.root):
        return tools
    try:
        server = Server(
            Path(settings["CIPHER_SOCRATICODE_NODE"]), Path(settings["CIPHER_SOCRATICODE_SERVER"]),
            settings["CIPHER_SOCRATICODE_MODEL"], int(settings["CIPHER_SOCRATICODE_DIMENSIONS"]),
        )
    except (KeyError, ValueError):
        return tools
    if not server.model.strip() or server.dimensions < 1:
        return tools
    return SocratiCodeTools(tools, server)


class SocratiCodeTools:
    def __init__(self, tools: WorkspaceTools, server: Server):
        self.root = tools.root
        self.tools = tools
        self.runtime = tools.runtime
        self.server = server

    def clear_logs(self) -> None:
        self.tools.clear_logs()

    @property
    def definitions(self) -> list[ToolDefinition]:
        return [*self.tools.definitions, *definitions()]

    async def prepare(self, name: str, arguments: dict[str, Any]) -> PreparedTool:
        if name not in ("codebase_status", "codebase_search"):
            return await self.tools.prepare(name, arguments)
        query = arguments.get("query")
        if name == "codebase_search":
            if (set(arguments) != {"query"} or not isinstance(query, str) or not query.strip()
                    or len(query) > 512 or not query.isprintable()):
                raise WorkspaceToolError("Provide one search query of up to 512 printable characters.")
        elif arguments:
            raise WorkspaceToolError("codebase_status takes no arguments.")
        preview = (
            f"Check local SocratiCode snapshot in {self.root}\n"
            f"Start {self.server.node} {self.server.entry}\n"
            "Read existing Qdrant metadata at 127.0.0.1:6333."
        )
        if query is not None:
            preview += (
                f"\nSend the query to LM Studio ({self.server.model}) at 127.0.0.1:1234."
                "\nSend the raw query and embedding vector to Qdrant at 127.0.0.1:6333."
                f"\n{json.dumps(query, ensure_ascii=False)}"
            )
        return PreparedTool(preview, lambda: self._run(query))

    async def _run(self, query: str | None) -> str:
        try:
            async with asyncio.timeout(TIMEOUT):
                self.server.verify_install(self.root)
                snapshot = (self.tools, self.server.model, self.server.dimensions)
                hashes = await asyncio.to_thread(check_snapshot, *snapshot)
                async with connect(self.server, self.root) as client:
                    status = await client.call("codebase_status", {"projectPath": str(self.root)})
                    chunks = check_status(status, self.root)
                    if query is None:
                        return f"Local SocratiCode snapshot · {chunks} chunks. Check hits against current files."
                    if hashes != await asyncio.to_thread(check_snapshot, *snapshot):
                        return _FALLBACK
                    text = await client.call("codebase_search", {
                        "projectPath": str(self.root), "query": query, "includeLinked": False, "limit": 5,
                    })
                    return verified_hits(text, self.tools, hashes)
        except (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError, RecursionError):
            return _FALLBACK
