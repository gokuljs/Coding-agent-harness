"""Optional, approval-gated access to an existing local SocratiCode snapshot."""

import asyncio
from collections.abc import Mapping
from http.client import HTTPException
from pathlib import Path
from typing import Any

from pydantic_ai.tools import ToolDefinition

from ..tools import PreparedTool, WorkspaceToolError, WorkspaceTools
from .client import Server, connect
from .snapshot import check_snapshot, check_status

TIMEOUT = 15
_FALLBACK = "SocratiCode snapshot unavailable or unverified. Use read, grep or glob."


def definitions() -> list[ToolDefinition]:
    return [ToolDefinition(
        name="codebase_status",
        description="Check the selected project's existing local SocratiCode index after approval.",
        parameters_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
        strict=False,
    )]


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
        self.server = server

    @property
    def definitions(self) -> list[ToolDefinition]:
        return [*self.tools.definitions, *definitions()]

    async def prepare(self, name: str, arguments: dict[str, Any]) -> PreparedTool:
        if name != "codebase_status":
            return await self.tools.prepare(name, arguments)
        if arguments:
            raise WorkspaceToolError("codebase_status takes no arguments.")
        preview = (
            f"Check local SocratiCode snapshot in {self.root}\n"
            f"Start {self.server.node} {self.server.entry}\n"
            "Read existing Qdrant metadata at 127.0.0.1:6333."
        )
        return PreparedTool(preview, self._run)

    async def _run(self) -> str:
        try:
            async with asyncio.timeout(TIMEOUT):
                self.server.verify_install(self.root)
                await asyncio.to_thread(check_snapshot, self.tools, self.server.model, self.server.dimensions)
                async with connect(self.server, self.root) as client:
                    status = await client.call("codebase_status", {"projectPath": str(self.root)})
                    chunks = check_status(status, self.root)
                    return f"Local SocratiCode snapshot · {chunks} chunks. Check hits against current files."
        except (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError, RecursionError):
            return _FALLBACK
