"""A single approved stdio MCP session with an installed SocratiCode release."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from ..tools import _kill_group
from .snapshot import collection

VERSION = "1.16.2"
_PROTOCOL = "2025-06-18"


@dataclass(frozen=True)
class Server:
    node: Path
    entry: Path
    model: str
    dimensions: int

    def verify_install(self, root: Path) -> None:
        # Check before launch. Older servers can ignore the snapshot flags on startup.
        for path in (self.node, self.entry):
            if not path.is_absolute() or not path.is_file() or path.resolve().is_relative_to(root):
                raise ValueError("Use an installed server outside this workspace.")
        if self.entry.parts[-2:] != ("dist", "index.js") or self.entry.resolve() != self.entry:
            raise ValueError("Expected the installed SocratiCode entry point.")
        package = json.loads((self.entry.parent.parent / "package.json").read_bytes())
        if package["name"] != "socraticode" or package["version"] != VERSION:
            raise ValueError("Unsupported SocratiCode release.")

    def environment(self, root: Path) -> dict[str, str]:
        return {
            "PATH": "/usr/bin:/bin",
            # Pin the verified path identity even if project config changes mid-search.
            "SOCRATICODE_PROJECT_ID": collection(root).removeprefix("codebase_"),
            "SOCRATICODE_WATCHER": "off",
            "SOCRATICODE_AUTO_RESUME": "off",
            "SOCRATICODE_AUTO_CLEANUP": "off",
            "QDRANT_MODE": "external",
            "QDRANT_URL": "http://127.0.0.1:6333",
            "EMBEDDING_PROVIDER": "lmstudio",
            "EMBEDDING_MODEL": self.model,
            "EMBEDDING_DIMENSIONS": str(self.dimensions),
            "LMSTUDIO_URL": "http://127.0.0.1:1234/v1",
            "OLLAMA_MODE": "external",
            "OLLAMA_URL": "http://127.0.0.1:1",
        }


class _Client:
    def __init__(self, process: asyncio.subprocess.Process):
        self.process = process
        self.sequence = 0

    async def _send(self, **fields) -> None:
        stream = self.process.stdin
        assert stream is not None
        stream.write(json.dumps({"jsonrpc": "2.0", **fields}).encode() + b"\n")
        await stream.drain()

    async def _request(self, method: str, params: dict) -> dict:
        self.sequence += 1
        await self._send(id=self.sequence, method=method, params=params)
        stream = self.process.stdout
        assert stream is not None
        for _ in range(100):
            message = json.loads(await stream.readline())
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise ValueError("Invalid MCP response.")
            if "id" not in message and message.get("method") == "notifications/message":
                continue
            if message.get("id") != self.sequence or "error" in message:
                raise ValueError("Unexpected MCP response.")
            return message["result"]
        raise ValueError("Too many MCP notifications.")

    async def initialize(self) -> None:
        result = await self._request("initialize", {
            "protocolVersion": _PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "cipher", "version": "0.1.0"},
        })
        server = result["serverInfo"]
        if (server["name"] != "socraticode" or server["version"] != VERSION
                or result["protocolVersion"] != _PROTOCOL or "tools" not in result["capabilities"]):
            raise ValueError("Unsupported MCP server.")
        await self._send(method="notifications/initialized")

    async def call(self, name: str, arguments: dict) -> str:
        result = await self._request("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict) or result.get("isError"):
            raise ValueError("MCP call failed.")
        match result["content"]:
            case [{"type": "text", "text": str(text)}]:
                return text
        raise ValueError("Expected a single MCP text response.")


@asynccontextmanager
async def connect(server: Server, root: Path) -> AsyncIterator[_Client]:
    process = await asyncio.create_subprocess_exec(
        server.node, server.entry, cwd=root, env=server.environment(root),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True, limit=512 * 1024,
    )
    try:
        client = _Client(process)
        await client.initialize()
        yield client
    finally:
        assert process.stdin is not None
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 1)
        except (TimeoutError, asyncio.CancelledError) as exc:
            _kill_group(process.pid)
            with suppress(TimeoutError):
                await asyncio.wait_for(process.communicate(), 1)
            if isinstance(exc, asyncio.CancelledError):
                raise
