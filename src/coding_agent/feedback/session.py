"""Bind checks to an approved process in the same workspace as the edit."""

from __future__ import annotations

import asyncio
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

from ..tools import _ProcessOutput, _capture
from .engine import FeedbackEngine
from .execution.processes import ProcessManager
from .permissions import VerificationCommand
from .providers import ProviderSet


class VerificationSession:
    """The scheduler serializes launches so only one approval can be pending."""

    def __init__(self, engine: FeedbackEngine, approve):
        self.engine = engine
        self.approve = approve
        self.root = engine.root
        self.manager = ProcessManager(self.root)
        self.provider = ProviderSet(self.root, self, self.authorize, self.execute)
        self._pending = None
        engine.providers.append(self.provider)

    async def _resolve(self, argv, cwd, definitions):
        return await asyncio.to_thread(VerificationCommand.local, self.root, argv, cwd, definitions)

    async def authorize(self, argv, cwd, definitions):
        self._pending = None
        approved = None

        async def resolve():
            nonlocal approved
            approved = await self._resolve(argv, cwd, definitions)
            return approved

        if not await self.approve(resolve) or approved is None:
            return False
        self._pending = approved, definitions
        return True

    async def start(self, key, argv, cwd):
        if self._pending is None:
            raise PermissionError("Verification requires approval.")
        approved, definitions = self._pending
        self._pending = None
        if approved != await self._resolve(argv, cwd, definitions):
            raise PermissionError("The approved command changed before execution.")
        return await self.manager.start(key, argv, cwd)

    async def stop(self, key):
        await self.manager.stop(key)

    async def execute(self, argv, cwd) -> _ProcessOutput:
        key = uuid4().hex
        started = monotonic_ns()
        child = await self.start(key, argv, cwd)
        truncated = timed_out = False
        stdout, stderr = bytearray(), bytearray()

        async def drain(stream, buffer):
            nonlocal truncated
            while chunk := await stream.read(8192):
                truncated |= _capture(buffer, chunk, prefix_only=False)

        try:
            async with asyncio.timeout(120):
                child.stdin.close()
                async with asyncio.TaskGroup() as group:
                    group.create_task(drain(child.stdout, stdout))
                    group.create_task(drain(child.stderr, stderr))
                    group.create_task(child.wait())
        except TimeoutError:
            timed_out = True
        finally:
            await self.stop(key)
        return _ProcessOutput(
            stdout.decode("utf-8", "replace"), child.returncode, truncated, timed_out,
            stderr.decode("utf-8", "replace"), (monotonic_ns() - started) // 1_000_000,
        )

    async def close(self):
        try:
            await self.provider.close()
        finally:
            await self.manager.close()
