import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from coding_agent.tools import WorkspaceToolError, WorkspaceTools


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        arena = tempfile.TemporaryDirectory()
        self.addCleanup(arena.cleanup)
        self.tools = WorkspaceTools(Path(arena.name))
        self.addAsyncCleanup(self.tools.runtime.close)
        self.requests = []
        self.status, self.body = 500, b'{"token":"canary","error":"database"}'

        async def handler(reader, writer):
            self.requests.append(await reader.readuntil(b"\r\n\r\n"))
            await reader.readexactly(2)
            writer.write(f"HTTP/1.1 {self.status} Response\r\nContent-Length: {len(self.body)}\r\n\r\n".encode())
            writer.write(self.body)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        self.server = await asyncio.start_server(handler, "127.0.0.1", 0)
        self.addAsyncCleanup(self.server.wait_closed)
        self.addCleanup(self.server.close)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/api/login"

    async def verify(self):
        tool = await self.tools.prepare("verify_http", {
            "url": self.url, "method": "POST", "body": "{}",
            "expected_status": 401, "expected_text": "Invalid credentials",
        })
        self.assertIn(self.url, tool.approval)
        return json.loads(await tool.execute())

    async def test_rechecks_the_actual_response_after_a_repair(self):
        result = await self.verify()
        self.assertTrue(self.requests[0].startswith(b"POST /api/login HTTP/1.1"))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["http_status"], 500)
        self.assertNotIn("canary", result["excerpt"])
        self.assertIn("database", result["excerpt"])
        self.assertGreaterEqual(result["duration_ms"], 0)
        self.status = 401
        self.assertEqual((await self.verify())["status"], "failed")
        self.body = b"Invalid credentials"
        self.assertEqual((await self.verify())["status"], "passed")

    async def test_external_request_requires_approval_and_never_runs_during_preparation(self):
        preview = await self.tools.prepare("verify_http", {"url": "https://example.org/"})
        self.assertIn("https://example.org/", preview.approval)
        self.assertIn("GET", preview.approval)
        with self.assertRaises(WorkspaceToolError):
            await self.tools.prepare("verify_http", {"url": "file:///tmp/test"})

    async def test_absence_of_expected_text_in_a_truncated_body_is_inconclusive(self):
        self.status = 401
        self.body = b"x" * 68000 + b"Invalid credentials"
        result = await self.verify()
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["excerpt"]), 2048)
