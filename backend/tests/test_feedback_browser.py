import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from coding_agent.tools import WorkspaceTools


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        arena = tempfile.TemporaryDirectory()
        self.addCleanup(arena.cleanup)
        self.tools = WorkspaceTools(Path(arena.name))
        self.addAsyncCleanup(self.tools.runtime.close)

    async def test_approval_names_the_page_and_each_extra_origin(self):
        item = await self.tools.prepare("browser", {
            "url": "http://localhost:3000", "extra_origins": ["https://assets.example.org"],
        })
        self.assertIn("http://localhost:3000", item.approval)
        self.assertIn("https://assets.example.org", item.approval)

    async def serve(self, handler):
        async def respond(reader, writer):
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                path = request.split()[1].decode()
                status, headers, html = handler(path)
                body = html.encode()
                writer.write(f"HTTP/1.1 {status} Result\r\nContent-Type: text/html\r\n"
                             f"{headers}Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode())
                writer.write(body)
                await writer.drain()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(respond, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        return f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    async def browse(self, url, **options):
        tool = await self.tools.prepare("browser", dict(url=url, **options))
        result = json.loads(await tool.execute())
        self.assertNotEqual(result["status"], "unavailable", result)
        return result

    @unittest.skipUnless(os.environ.get("CIPHER_BROWSER_SMOKE") == "1", "Run with CIPHER_BROWSER_SMOKE=1")
    async def test_browser_reads_semantics_and_blocks_subrequests_and_redirects(self):
        seen = []
        other = await self.serve(lambda path: (200, "", str(seen.append(path))))

        def page(path):
            if path == "/redirect":
                return 302, f"Location: {other}/blocked\r\n", ""
            if path == "/missing":
                return 404, "", "Missing"
            return 200, "", f"""
<button aria-label="Join">Sign up</button>
<script>console.error('fixture error')</script>
<img src="{other}/direct"><img src="/redirect"><img src="/missing">
"""
        result = await self.browse(await self.serve(page))
        self.assertIn("Sign up", result["text"])
        self.assertIn("Join", result["accessibility"])
        self.assertIn("fixture error", str(result["console"]))
        self.assertIn("404", str(result["network"]))
        self.assertGreaterEqual(result["blocked"], 2)
        self.assertEqual(seen, [])
