import asyncio
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from coding_agent.tools import WorkspaceTools, WorkspaceToolError


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        arena = tempfile.TemporaryDirectory()
        self.addCleanup(arena.cleanup)
        self.root = Path(arena.name)
        self.tools = WorkspaceTools(self.root)

    async def service(self, action, **args):
        tool = await self.tools.prepare("service", {"name": "api", "action": action, **args})
        if action == "start":
            self.assertIn("python", tool.approval)
        return json.loads(await tool.execute())

    async def test_disabled_providers_cannot_be_prepared_or_launched_after_approval(self):
        self.addAsyncCleanup(self.tools.runtime.close)
        path = self.root / ".cipher/feedback.toml"
        path.parent.mkdir()
        service = {"action": "start", "name": "api", "argv": [sys.executable, "-c", "pass"]}
        pending = await self.tools.prepare("service", service)
        self.assertIsNotNone(pending.approval)
        path.write_text("[runtime]\nenabled=false\n[browser]\nenabled=false\n[terminal]\nenabled=false")
        for name, args in (
            ("service", service), ("terminal", service),
            ("browser", {"url": "http://localhost/"}), ("verify_http", {"url": "http://localhost/"}),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(WorkspaceToolError, "disabled"):
                await self.tools.prepare(name, args)
        with self.assertRaisesRegex(WorkspaceToolError, "disabled"):
            await pending.execute()
        self.assertFalse(self.tools.runtime.services)

    async def test_disable_still_allows_stopping_a_service(self):
        self.addAsyncCleanup(self.tools.runtime.close)
        await self.service("start", argv=[sys.executable, "-c", "import time; time.sleep(30)"])
        path = self.root / ".cipher/feedback.toml"
        path.parent.mkdir()
        path.write_text("[feedback]\nenabled=false")
        with self.assertRaisesRegex(WorkspaceToolError, "disabled"):
            await self.service("status")
        self.assertEqual((await self.service("stop"))["status"], "stopped")

    async def test_session_close_stops_its_services(self):
        from coding_agent.agent import AgentSession

        self.addAsyncCleanup(self.tools.runtime.close)
        session = AgentSession(None, self.tools, lambda _: None)
        await self.service("start", argv=[sys.executable, "-u", "-c",
                           "import time; print('ready'); time.sleep(30)"], ready_text="ready")
        child = self.tools.runtime.services["api"].process
        await session.close()
        self.assertIsNotNone(child.returncode)

    async def test_start_waits_for_approval_and_reports_a_crash_after_readiness(self):
        self.assertIn("service", [tool.name for tool in self.tools.definitions])
        self.addAsyncCleanup(self.tools.runtime.close)
        command = [sys.executable, "-u", "-c", """
import pathlib, time
print('x' * 40000)
print('ready')
while not pathlib.Path('crash').exists():
    time.sleep(.02)
raise RuntimeError('server failed')
"""]
        result = await self.service("start", argv=command, ready_text="ready")
        self.assertEqual(result["status"], "ready")
        self.assertLessEqual(len(result["logs"]), 8192)
        (self.root / "crash").touch()
        async with asyncio.timeout(5):
            while (status := await self.service("status"))["status"] == "ready":
                await asyncio.sleep(.02)
            self.assertEqual(status["status"], "crashed")
            self.assertNotEqual(status["exit_code"], 0)
            self.assertIn("RuntimeError: server failed", status["logs"])

    async def test_timed_out_start_frees_the_name_and_cancellation_releases_the_port(self):
        self.addAsyncCleanup(self.tools.runtime.close)
        result = await self.service("start", argv=[sys.executable, "-c", "import time; time.sleep(30)"],
                                    ready_text="ready", timeout_seconds=.15)
        self.assertEqual(result["status"], "timeout")
        server = [sys.executable, "-c", """
import socket, pathlib, time
s = socket.socket()
s.bind(('127.0.0.1', 0))
s.listen()
pathlib.Path('port').write_text(str(s.getsockname()[1]))
time.sleep(30)
"""]
        task = asyncio.create_task(self.service("start", argv=server, ready_text="never"))
        async with asyncio.timeout(5):
            while not (self.root / "port").exists():
                await asyncio.sleep(.02)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", int((self.root / "port").read_text())))

    async def test_starts_only_after_execute_and_rejects_outside_directories(self):
        self.addAsyncCleanup(self.tools.runtime.close)
        arguments = dict(name="api", action="start", argv=[sys.executable, "-u", "-c",
                         "open('file', 'w').close(); print('boot'); import time; time.sleep(20)"], ready_text="boot")
        pending = await self.tools.prepare("service", arguments)
        self.assertFalse((self.root / "file").exists())
        self.assertIn("boot", await pending.execute())
        self.assertTrue((self.root / "file").exists())
        self.assertEqual((await self.service("stop"))["status"], "stopped")
        with self.assertRaises(WorkspaceToolError):
            await self.service("start", argv=arguments["argv"], cwd="..")

    async def test_an_existing_listener_cannot_make_a_new_service_look_ready(self):
        self.addAsyncCleanup(self.tools.runtime.close)
        with socket.socket() as existing:
            existing.bind(("127.0.0.1", 0))
            existing.listen()
            port = existing.getsockname()[1]
            with self.assertRaisesRegex(WorkspaceToolError, str(port)):
                await self.service("start", ready_port=port, argv=[
                    sys.executable, "-c", "import time; time.sleep(30)",
                ])
            self.assertNotIn("api", self.tools.runtime.services)

        result = await self.service("start", ready_port=port, argv=[
            sys.executable, "-c", """
import socket, sys, time
server = socket.socket()
server.bind(("127.0.0.1", int(sys.argv[1])))
server.listen()
time.sleep(30)
""", str(port),
        ])
        self.assertEqual(result["status"], "ready")
