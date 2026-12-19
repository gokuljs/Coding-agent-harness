"""The session owns background processes, including those cancelled during launch."""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_agent.feedback.execution.processes import ProcessManager


class ProcessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        arena = tempfile.TemporaryDirectory()
        self.addCleanup(arena.cleanup)
        self.root = Path(arena.name).resolve()
        self.manager = ProcessManager(self.root)
        self.addAsyncCleanup(self.manager.close)

    async def test_keeps_stdio_across_requests_without_inheriting_api_keys(self):
        command = [sys.executable, "-u", "-c", """
import os, sys
print(os.getenv("API_KEY", "absent"))
for i, line in enumerate(sys.stdin):
    print(i, line.strip())
"""]
        with patch.dict(os.environ, API_KEY="sensitive"):
            child = await self.manager.start("language", command)
        async with asyncio.timeout(5):
            self.assertEqual(await child.stdout.readline(), b"absent\n")
            for i in range(2):
                handle = await self.manager.start("language", command)
                handle.stdin.write(b"input\n")
                await handle.stdin.drain()
                self.assertEqual(await handle.stdout.readline(), f"{i} input\n".encode())
        with self.assertRaises(ValueError):
            await self.manager.start("language", ["different"])

    async def test_close_stops_descendants_even_if_the_leader_exited(self):
        child = await self.manager.start("server", [sys.executable, "-u", "-c", """
import subprocess
print(subprocess.Popen(["sleep", "30"]).pid)
"""])
        async with asyncio.timeout(5):
            await child.stdout.readline()
            while child.returncode is None:
                await asyncio.sleep(0.01)
            await self.manager.close()
            # The grandchild inherited this pipe. Reading EOF proves it also exited.
            self.assertEqual(await child.stdout.read(), b"")
        with self.assertRaises(RuntimeError):
            await self.manager.start("next", ["sleep", "30"])

    async def test_cancel_during_startup_reaps_the_real_process(self):
        started = asyncio.Event()
        spawn = asyncio.create_subprocess_exec
        children = []

        async def delayed(*args, **kwargs):
            children.append(await spawn(*args, **kwargs))
            started.set()
            await asyncio.sleep(0.05)
            return children[0]

        async with asyncio.timeout(5):
            with patch("asyncio.create_subprocess_exec", delayed):
                task = asyncio.create_task(self.manager.start("server", ["sleep", "30"]))
                await started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertIsNotNone(children[0].returncode)

    async def test_rejects_an_escaping_directory(self):
        (self.root / "escape").symlink_to(self.root.parent)
        with self.assertRaises(ValueError):
            await self.manager.start("test", ["pwd"], cwd=self.root / "escape")
