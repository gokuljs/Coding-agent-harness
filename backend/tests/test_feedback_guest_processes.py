import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from coding_agent.microvm import MicroVMTools, RemoteHTTPError, _request
from coding_agent.microvm_runner import RunnerServer


class GuestProcessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.guest = root / "guest"
        self.server = RunnerServer(("127.0.0.1", 0), self.guest)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"
        local = root / "local"
        local.mkdir()

        class AWS:
            def run_microvm(self, **kwargs):
                return {"microvmId": "fixture", "endpoint": "fixture.on.aws"}

            def create_microvm_auth_token(self, **kwargs):
                return {"authToken": {"X-aws-proxy-auth": "fixture"}}

            def terminate_microvm(self, **kwargs):
                pass

        def bridge(endpoint, token, secret, path, data):
            return _request(self.endpoint, token, secret, path, data)

        self.tools = MicroVMTools(local, "us-east-1", "arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher", "1", aws=AWS(), request=bridge)
        self.addAsyncCleanup(self.tools.close)

    async def test_verification_uses_the_guest_and_a_disposable_source_mirror(self):
        from coding_agent.feedback.engine import FeedbackEngine
        from coding_agent.feedback.session import VerificationSession
        engine = FeedbackEngine(self.tools.root, "microvm")
        grants = []

        async def approve(resolve):
            grants.append(await resolve())
            return True

        verify = VerificationSession(engine, approve, self.tools)
        self.addAsyncCleanup(verify.close)
        self.assertFalse(self.guest.exists())
        (self.tools.root / "check.py").write_text("raise AssertionError('host copy ran')")
        await self.tools.ensure_started()
        (self.guest / "check.py").write_text("open('guest-only', 'w').close(); print('1 passed in 0.1s')")
        await engine.refresh()
        self.assertIn("guest-only", (engine.root / "check.py").read_text())
        command = (sys.executable, "check.py")
        self.assertTrue(await verify.authorize(command, engine.root, ()))
        self.assertEqual(grants[-1].environment, "microvm")
        self.assertIn(self.tools.image, grants[-1].image_version)
        result = await verify.execute(command, engine.root)
        self.assertEqual(result.exit_code, 0)
        self.assertTrue((self.guest / "guest-only").is_file())
        self.assertFalse((self.tools.root / "guest-only").exists())
        self.assertTrue(await verify.authorize(command, engine.root, ()))
        (self.guest / "check.py").write_text("raise AssertionError('changed')")
        with self.assertRaises(PermissionError):
            await verify.execute(command, engine.root)
        await verify.close()
        self.assertFalse(engine.root.exists())

    async def test_guest_reuses_process_across_calls_and_stops_it_on_close(self):
        command = [sys.executable, "-u", "-c", """
import sys
open("starts", "a").write("1")
for i, line in enumerate(sys.stdin):
    print(i)
    print(line, end="")
"""]
        manager = self.tools.processes
        self.assertFalse(self.guest.exists())
        async with asyncio.timeout(10):
            for i in range(2):
                child = await manager.start("language", command, cwd=manager.root)
                child.stdin.write(b"query\n")
                await child.stdin.drain()
                self.assertEqual(await child.stdout.readline(), f"{i}\n".encode())
                self.assertEqual(await child.stdout.readexactly(6), b"query\n")
            self.assertEqual((self.guest / "starts").read_text(), "1")
            self.assertFalse((self.tools.root / "starts").exists())
            await self.tools.close()
            with self.assertRaises(ProcessLookupError):
                os.kill(child.pid, 0)

    async def test_service_checks_remain_in_the_guest_across_calls(self):
        start = await self.tools.prepare("service", {
            "action": "start", "name": "web", "ready_text": "started",
            "argv": [sys.executable, "-u", "-c",
                     "open('note', 'w').close(); print('started'); import time; time.sleep(30)"],
        })
        self.assertIn("Sandbox", start.approval)
        self.assertFalse((self.guest / "note").exists())
        self.assertEqual(json.loads(await start.execute())["status"], "ready")
        self.assertTrue((self.guest / "note").is_file())
        self.assertFalse((self.tools.root / "note").exists())
        for action, state in [("status", "ready"), ("stop", "stopped")]:
            tool = await self.tools.prepare("service", {"action": action, "name": "web"})
            self.assertEqual(json.loads(await tool.execute())["status"], state)

    async def test_absent_binary_allows_fallback_without_swallowing_transport_errors(self):
        with self.assertRaises(FileNotFoundError):
            await self.tools.processes.start("absent", ["cipher-missing-language-server"])

    async def test_rejects_unauthenticated_and_escaping_requests(self):
        await self.tools.prepare("read", {"path": "missing"})
        body = {"action": "start", "id": "test", "cwd": "..", "argv": ["touch", "outside"]}
        with self.assertRaises(RemoteHTTPError) as failure:
            _request(self.endpoint, "", "x" * 32, "/process", body)
        self.assertEqual(failure.exception.status, 401)
        with self.assertRaises(RemoteHTTPError) as failure:
            await self.tools._send("/process", body)
        self.assertEqual(failure.exception.status, 400)
        self.assertFalse((self.guest.parent / "outside").exists())


class GuestPackageTests(unittest.TestCase):
    def test_runner_imports_from_packaged_files_without_a_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "image.zip"
            repo = Path(__file__).resolve().parents[2]
            subprocess.run([sys.executable, str(repo / "sandbox/package.py"), str(archive)],
                           cwd=directory, check=True, capture_output=True)
            subprocess.run([sys.executable, "-I", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
import coding_agent.microvm_runner
import coding_agent.feedback.execution.guest
assert coding_agent.feedback.execution.guest.__file__.startswith(sys.argv[1])
""", str(archive)], cwd=directory, check=True)
