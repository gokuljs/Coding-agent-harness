import asyncio
import json
import os
import socket
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_agent import local_services
from coding_agent.native_sandbox import IsolationError, NativeSandbox
from coding_agent.tools import WorkspaceToolError


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def get(port):
    async with asyncio.timeout(3):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"GET /index.html HTTP/1.0\r\n\r\n")
            return (await reader.read()).split(b"\r\n\r\n", 1)[-1]
        finally:
            writer.close()
            await writer.wait_closed()


class LocalServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.services = local_services.LocalServices(self.root)
        self.addAsyncCleanup(self.services.close)

    async def action(self, action, name="web", **options):
        tool = await self.services.prepare("service", dict(name=name, action=action, **options))
        return json.loads(await tool.execute())

    async def test_server_has_a_private_copy_and_stops_with_the_task(self):
        (self.root / "index.html").write_text("original")
        port = free_port()
        code = """
import http.server, sys
from pathlib import Path
Path('index.html').write_text('preview')
try:
    Path(sys.argv[2]).write_text('escaped')
except OSError:
    pass
http.server.HTTPServer(('127.0.0.1', int(sys.argv[1])), http.server.SimpleHTTPRequestHandler).serve_forever()
"""
        start = await self.services.prepare("service", dict(
            name="web", action="start", ready_port=port,
            argv=[sys._base_executable, "-IS", "-c", code, str(port), str(self.root / "outside")],
        ))
        self.assertTrue(start.auto_eligible)
        self.assertIn("web", start.approval)
        result = json.loads(await start.execute())
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(await get(port), b"preview")
        self.assertEqual((self.root / "index.html").read_text(), "original")
        self.assertFalse((self.root / "outside").exists())
        await self.services.end_task()
        self.assertFalse(self.services.keep("web"))
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)

    async def test_keep_requires_a_running_service_and_does_not_follow_a_reused_name(self):
        self.assertFalse(self.services.keep("web"))
        args = dict(argv=["/bin/sh", "-c", "echo ready; exec sleep 30"], ready_text="ready")
        await self.action("start", **args)
        self.assertTrue(self.services.keep("web"))
        await self.services.end_task()
        self.assertEqual((await self.action("status"))["status"], "ready")
        self.assertEqual((await self.action("stop"))["status"], "stopped")
        self.assertFalse(self.services.keep("web"))
        await self.action("start", **args)
        await self.services.end_task()
        with self.assertRaisesRegex(WorkspaceToolError, "Unknown service"):
            await self.action("status")

    async def test_terminal_commands_are_reviewed_and_use_a_disposable_copy(self):
        script = 'echo ready > copy; cat copy; read line; echo "$line" > "$1"; echo ok:$line; exec sleep 30'
        args = dict(name="shell", action="start", expected_text="ready",
                    argv=["/bin/sh", "-c", script, "shell", str(self.root / "outside")])
        start = await self.services.prepare("terminal", args)
        self.assertFalse(start.auto_eligible)
        self.assertIn("Sandboxed terminal", start.approval)
        result = json.loads(await start.execute())
        self.assertEqual(result["status"], "passed", result)
        self.assertFalse((self.root / "copy").exists())
        self.assertFalse(self.services.keep("shell"))
        send = await self.services.prepare("terminal", dict(
            name="shell", action="interact", keys="world\n", expected_text="ok:world",
        ))
        self.assertFalse(send.auto_eligible)
        self.assertIn("world", send.approval)
        response = json.loads(await send.execute())
        self.assertEqual(response["status"], "passed", response)
        self.assertFalse((self.root / "outside").exists())
        await self.services.end_task()
        with self.assertRaisesRegex(WorkspaceToolError, "Unknown terminal"):
            await self.services.prepare("terminal", dict(name="shell", action="interact", keys="ignored"))

    async def test_timeout_and_early_exit_release_the_service(self):
        result = await self.action("start", argv=["/bin/sleep", "30"], ready_text="never", timeout_seconds=.1)
        self.assertEqual(result["status"], "timeout")
        self.assertFalse(self.services.keep("web"))
        result = await self.action("start", argv=["/bin/sh", "-c", "exit 3"], ready_text="never")
        self.assertEqual(result["exit_code"], 3)
        self.assertFalse(self.services.keep("web"))

    async def test_unverified_sandbox_cannot_offer_automatic_approval(self):
        with patch.object(NativeSandbox, "verify", side_effect=IsolationError("unavailable")):
            with self.assertRaises((WorkspaceToolError, IsolationError)):
                await self.services.prepare("service", dict(action="start", name="web", argv=["/bin/echo"]))
        self.assertFalse(self.services.keep("web"))

    async def test_linux_preview_waits_for_the_guest_then_accepts_repeated_loopback_requests(self):
        # Separate host and guest ports let us exercise the bridge without a Linux network namespace.
        address = self.root / "preview.sock"
        port = free_port()
        relay = local_services._Preview(port)
        self.addAsyncCleanup(relay.close)
        await relay.open(address)
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)

        (self.root / "index.html").write_text("isolated")
        guest = free_port()
        child = await asyncio.create_subprocess_exec(
            sys._base_executable, "-IS", "-c", local_services._FORWARD, str(address), str(guest),
            sys._base_executable, "-IS", "-m", "http.server", str(guest), "--bind", "127.0.0.1",
            cwd=self.root, start_new_session=True, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(4):
                while True:
                    try:
                        self.assertEqual(await get(port), b"isolated")
                        break
                    except ConnectionRefusedError:
                        await asyncio.sleep(.05)
            self.assertEqual(await get(port), b"isolated")
        finally:
            os.killpg(child.pid, 9)
            await child.wait()
        await relay.close()
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
