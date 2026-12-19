"""Carry language server stdio over the existing authenticated guest connection."""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from pathlib import Path


class _Writer:
    def __init__(self, child):
        self.child = child
        self.buffer = bytearray()

    def write(self, data: bytes):
        self.buffer.extend(data)

    async def drain(self):
        data = base64.b64encode(self.buffer).decode()
        self.buffer.clear()
        await self.child.request("write", data=data)


class _Reader:
    def __init__(self, child, stream):
        self.child = child
        self.stream = stream
        self.buffer = bytearray()
        self.eof = False

    async def _receive(self):
        response = await self.child.request("read", stream=self.stream)
        if not response.get("pending"):
            chunk = base64.b64decode(response["data"], validate=True)
            self.buffer.extend(chunk)
            self.eof = not chunk

    def _take(self, size):
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    async def read(self, size=-1):
        while not self.eof and (size < 0 or (size and not self.buffer)):
            await self._receive()
        return self._take(len(self.buffer) if size < 0 else size)

    async def readline(self):
        while b"\n" not in self.buffer and not self.eof:
            if len(self.buffer) > 65536:
                raise ValueError("Guest process line too long.")
            await self._receive()
        return self._take(self.buffer.find(b"\n") + 1 or len(self.buffer))

    async def readexactly(self, size):
        while len(self.buffer) < size and not self.eof:
            await self._receive()
        result = self._take(size)
        if len(result) < size:
            raise asyncio.IncompleteReadError(result, size)
        return result


class RemoteProcess:
    def __init__(self, send, key, response):
        self.send = send
        self.key = key
        self.pid = response["pid"]
        self.returncode = response["returncode"]
        self.stdin = _Writer(self)
        self.stdout = _Reader(self, "stdout")
        self.stderr = _Reader(self, "stderr")

    async def request(self, action, **args):
        response = await self.send("/process", dict(action=action, id=self.key, **args))
        if response.get("returncode") is not None:
            self.returncode = response["returncode"]
        return response

    async def wait(self):
        while self.returncode is None:
            await asyncio.sleep(.2)
            await self.request("status")
        return self.returncode


class RemoteProcesses:
    root = Path("/workspaces/project")

    def __init__(self, launch, send):
        self.launch = launch
        self.send = send
        self.keys = set()

    async def fingerprint(self, argv, cwd, definitions):
        await self.launch()
        response = await self.send("/process", dict(
            action="fingerprint", id="verification", argv=list(argv), cwd=str(cwd), definitions=definitions,
        ))
        if response.get("unavailable"):
            raise FileNotFoundError("The guest checker is unavailable.")
        return response["digest"]

    async def start(self, key, argv, cwd=None, *, digest=None, definitions=()):
        path = (self.root / (cwd or ".")).relative_to(self.root)
        if ".." in path.parts:
            raise ValueError("Process directory must be inside the guest workspace.")
        await self.launch()
        body = dict(action="start", id=key, argv=list(argv), cwd=str(path))
        if digest is not None:
            body.update(digest=digest, definitions=definitions)
        self.keys.add(key)
        start = asyncio.create_task(self.send("/process", body))
        try:
            response = await asyncio.shield(start)
            if response.get("unavailable"):
                self.keys.discard(key)
                raise FileNotFoundError("Guest executable or working directory unavailable.")
            return RemoteProcess(self.send, key, response)
        except asyncio.CancelledError:
            with suppress(Exception):
                await start
                await self.stop(key)
            raise

    async def stop(self, key):
        if key in self.keys:
            await self.send("/process", dict(action="stop", id=key))
            self.keys.discard(key)

    async def close(self):
        await asyncio.gather(*(self.stop(key) for key in self.keys), return_exceptions=True)
