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

    @unittest.skipUnless(os.environ.get("CIPHER_BROWSER_SMOKE") == "1", "Run with CIPHER_BROWSER_SMOKE=1")
    async def test_mobile_submit_is_off_screen_until_repaired(self):
        style = "@media (max-width: 500px) {button {position: fixed; left: 650px}}"

        def form(path):
            return 200, "", f"""
<style>{style}</style>
<form onsubmit="event.preventDefault(); document.querySelector('p').textContent='Hello '+this.user.value">
<input name=user><button>Join</button></form><p></p>
"""
        url = await self.serve(form)

        async def submit(width):
            return await self.browse(url, width=width, height=600, steps=[
                {"action": "fill", "selector": "input", "value": "Alex"},
                {"action": "click", "selector": "button"},
            ], expected_text="Hello Alex")

        self.assertEqual((await submit(1024))["status"], "passed")
        mobile = await submit(375)
        self.assertEqual(mobile["status"], "failed")
        self.assertIn("viewport", mobile["reason"])
        style = ""
        self.assertEqual((await submit(375))["status"], "passed")

    @unittest.skipUnless(os.environ.get("CIPHER_BROWSER_SMOKE") == "1", "Run with CIPHER_BROWSER_SMOKE=1")
    async def test_detects_a_color_regression_without_recording_a_screenshot(self):
        color = "green"
        url = await self.serve(lambda path: (200, "", f'<body style="background:{color}">Ready</body>'))
        original = await self.browse(url, screenshot=True)
        self.assertNotIn("png", original)
        self.assertIn("colors", original["unverified"])
        color = "red"
        updated = await self.browse(url, expected_screenshot=original["screenshot_sha256"])
        self.assertEqual(updated["status"], "failed")
        self.assertIn("screenshot", updated["reason"])

    async def test_only_an_opted_in_vision_model_receives_images_and_recordings_remain_text(self):
        from unittest.mock import AsyncMock, patch
        from pydantic_ai.messages import BinaryContent, ModelRequest, ToolReturnPart
        from coding_agent.feedback.providers.browser import BrowserResult
        from coding_agent.providers import configured_model
        from coding_agent.recording import serialize_model_request

        png = b"\x89PNG\r\n\x1a\n" + b"canary"
        for enabled in (False, True):
            with patch.dict(os.environ, {"CIPHER_MODEL_VISION": "1" if enabled else "0"}):
                client = configured_model({
                    "CODING_AGENT_PROVIDER": "openai", "CODING_AGENT_MODEL": "gpt-4o", "OPENAI_API_KEY": "test",
                })
            result = BrowserResult("text view", png)
            part = ToolReturnPart(tool_name="browser", content=result, tool_call_id="id")
            request = [ModelRequest(parts=[part])]
            with patch("coding_agent.providers.model_request", new_callable=AsyncMock) as send:
                await client.request(request, [])
            sent = send.await_args.args[1][0].parts[0].content
            if enabled:
                self.assertIsInstance(sent[-1], BinaryContent)
                self.assertEqual(sent[-1].data, png)
            else:
                self.assertEqual(sent, "text view")
            wire = serialize_model_request(request, [])
            self.assertEqual(wire["messages"][0]["parts"][0]["content"], "text view")

    async def test_active_verification_preserves_an_approved_image_for_one_request(self):
        from pydantic_ai.messages import BinaryContent, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
        from coding_agent.context import prepare_request
        from coding_agent.feedback.formatting import with_feedback
        from coding_agent.feedback.providers.browser import BrowserResult
        from coding_agent.providers import PydanticModelClient
        from unittest.mock import Mock

        client = PydanticModelClient(Mock(model_name="test"))
        client._vision = True
        result = BrowserResult("view", b"\x89PNG\r\n\x1a\ncanary")
        history = [
            ModelResponse([ToolCallPart("browser", {}, "capture")]),
            ModelRequest([ToolReturnPart("browser", result, "capture")]),
        ]
        for expected in (1, 0):
            request = with_feedback(prepare_request(history, []), "tests failed")
            messages = client._with_screenshots(request.messages)
            self.assertIn("tests failed", str(messages[-1].parts))
            images = [item for part in messages[-1].parts if isinstance(part.content, list)
                      for item in part.content if isinstance(item, BinaryContent)]
            self.assertEqual(len(images), expected)
        self.assertNotIn("tests failed", str(history))
