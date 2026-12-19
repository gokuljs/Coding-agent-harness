"""Session-scoped language servers over the local or guest process manager."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.tools import ToolDefinition


class SymbolQuery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    action: Literal["definition", "references", "hover", "signature"]
    path: str = Field(min_length=1)
    line: int = Field(ge=1)
    column: int = Field(ge=1)


LANGUAGE_TOOL = ToolDefinition(
    name="code_intelligence",
    description="Query a workspace document at a one-based line and UTF-16 column.",
    parameters_json_schema=SymbolQuery.model_json_schema(),
    strict=False,
)


class LanguageServerError(Exception):
    """The server could not supply reliable evidence."""


class _Unversioned(LanguageServerError):
    """The client must reopen the current file in a fresh server."""


async def _discard(stream) -> None:
    while await stream.read(8192):
        pass


class _Client:
    """Serialize requests and handle server requests while awaiting results."""

    def __init__(self, process, root: Path, grant: str):
        self.grant = grant
        self.process = process
        self.workspace = {"uri": root.as_uri(), "name": root.name}
        self.versions: dict[str, int] = {}
        self.sequence = 0
        self.stderr = asyncio.create_task(_discard(process.stderr))

    async def send(self, **payload) -> None:
        body = json.dumps({"jsonrpc": "2.0", **payload}, ensure_ascii=False).encode()
        self.process.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        await self.process.stdin.drain()

    async def _read(self) -> dict:
        length = 0
        while header := await self.process.stdout.readline():
            if header == b"\r\n":
                break
            name, _, value = header.partition(b":")
            if name.lower() == b"content-length":
                length = int(value)
        if not header or not 0 < length <= 8 * 1024 * 1024:
            raise LanguageServerError("Invalid or missing language server frame")
        message = json.loads(await self.process.stdout.readexactly(length))
        if not isinstance(message, dict):
            raise LanguageServerError("Invalid language server response")
        return message

    async def _receive(self, document: str | None = None) -> Any:
        while True:
            message = await self._read()
            if "method" not in message:
                if document is None and message.get("id") == self.sequence:
                    if "error" in message:
                        raise LanguageServerError("Language server rejected the request")
                    return message.get("result")
                continue
            method = message["method"]
            params = message.get("params", {})
            if "id" in message:
                if method == "workspace/configuration":
                    result = [None for _ in params.get("items", [])]
                elif method == "workspace/workspaceFolders":
                    result = [self.workspace]
                elif method in {"client/registerCapability", "client/unregisterCapability", "window/workDoneProgress/create"}:
                    result = None
                else:
                    # Never execute server-supplied commands or edits.
                    await self.send(id=message["id"], error={"code": -32601, "message": "Unsupported request"})
                    continue
                await self.send(id=message["id"], result=result)
            elif document and method == "textDocument/publishDiagnostics" and params.get("uri") == document:
                version = params.get("version")
                if version is None:
                    if self.versions[document] > 1:
                        raise _Unversioned
                elif version != self.versions[document]:
                    continue
                return params["diagnostics"]

    async def request(self, method: str, **params) -> Any:
        self.sequence += 1
        await self.send(method=method, id=self.sequence, params=params)
        return await self._receive()

    async def initialize(self) -> None:
        response = await self.request(
            "initialize", processId=None, rootUri=self.workspace["uri"], workspaceFolders=[self.workspace],
            capabilities={
                "workspace": {"configuration": True, "workspaceFolders": True},
                "textDocument": {"publishDiagnostics": {"versionSupport": True}, "diagnostic": {}},
            },
        )
        self.pull = response["capabilities"].get("diagnosticProvider") not in (None, False)
        await self.send(method="initialized", params={})

    async def sync(self, uri: str, language: str, text: str) -> None:
        version = self.versions.get(uri, 0) + 1
        self.versions[uri] = version
        document = {"uri": uri, "version": version}
        if version == 1:
            await self.send(method="textDocument/didOpen", params={
                "textDocument": {**document, "languageId": language, "text": text},
            })
        else:
            await self.send(method="textDocument/didChange", params={
                "textDocument": document, "contentChanges": [{"text": text}],
            })

    async def diagnostics(self, uri: str) -> list[dict]:
        if self.pull:
            report = await self.request("textDocument/diagnostic", textDocument={"uri": uri})
            diagnostics = report["items"]
        else:
            diagnostics = await self._receive(uri)
        if not isinstance(diagnostics, list):
            raise LanguageServerError("Invalid diagnostic report")
        return diagnostics


class LanguageServers:
    """Start only pre-approved commands. An interrupted stream is never reused."""

    def __init__(self, manager, timeout: float = 15):
        self.manager = manager
        self.timeout = timeout
        self._clients: dict[str, _Client] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def _document(self, argv: tuple[str, ...], cwd: Path, path: Path, language: str, text: str, grant: str):
        key = "lsp-" + hashlib.sha256(json.dumps([str(cwd), *argv]).encode()).hexdigest()[:24]
        async with self._locks.setdefault(key, asyncio.Lock()):
            try:
                async with asyncio.timeout(self.timeout):
                    client = self._clients.get(key)
                    # An identical argv can point to a different executable,
                    # script or project configuration after an edit.
                    if client is not None and client.grant != grant:
                        await self._stop(key)
                        client = None
                    if client is None:
                        process = await self.manager.start(key, argv, cwd=cwd)
                        self._clients[key] = client = _Client(process, cwd, grant)
                        await client.initialize()
                    await client.sync(path.as_uri(), language, text)
                    yield client
            except BaseException:
                await self._stop(key)
                raise

    async def diagnostics(
        self, argv: tuple[str, ...], cwd: Path, path: Path, language: str, text: str,
        *, grant: str,
    ) -> list[dict]:
        try:
            async with self._document(argv, cwd, path, language, text, grant) as client:
                return await client.diagnostics(path.as_uri())
        except _Unversioned:
            # A push without a version could be a delayed result from any
            # previous edit. Ask a fresh process about this revision alone.
            async with self._document(argv, cwd, path, language, text, grant) as client:
                return await client.diagnostics(path.as_uri())

    async def query(
        self, query: SymbolQuery, argv: tuple[str, ...], cwd: Path, path: Path, language: str, text: str,
        *, grant: str,
    ) -> str:
        method = "signatureHelp" if query.action == "signature" else query.action
        params = {
            "textDocument": {"uri": path.as_uri()},
            "position": {"line": query.line - 1, "character": query.column - 1},
        }
        if method == "references":
            params["context"] = {"includeDeclaration": True}
        async with self._document(argv, cwd, path, language, text, grant) as client:
            result = await client.request("textDocument/" + method, **params)
        rendered = json.dumps(result, ensure_ascii=False)
        return rendered if len(rendered) <= 8192 else rendered[:8192] + "\n[Results truncated]"

    async def _stop(self, key: str) -> None:
        client = self._clients.pop(key, None)
        if client:
            client.stderr.cancel()
            await asyncio.gather(client.stderr, return_exceptions=True)
            await self.manager.stop(key)

    async def close(self) -> None:
        await asyncio.gather(*(self._stop(key) for key in tuple(self._clients)))
