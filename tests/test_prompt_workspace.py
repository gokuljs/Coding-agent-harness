"""A successful action is never enough to publish a Local prompt."""
import asyncio
import tempfile
import unittest
from pathlib import Path

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.agent import AgentSession
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.tools import WorkspaceTools


class LocalPublication(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.events = asyncio.Queue()
        self.session = AgentSession(self, WorkspaceTools(self.root), self.events.put_nowait,
                                    feedback=FeedbackEngine(self.root))
        self.session.configure_verification()
        self.addAsyncCleanup(self.session.close)
        self.calls = 0
        self.visible = []
        self.path = self.root / "note.md"

    async def request(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            return ModelResponse([ToolCallPart("write", {"path": str(self.path), "content": "hello"})])
        self.visible.append(self.path.exists())
        if self.calls == 2:
            return ModelResponse([ToolCallPart("read", {"path": str(self.path)})])
        self.result = messages[-1].parts[0].content
        return ModelResponse([TextPart("done")])

    async def send(self, kind="prompt", *, approve=True):
        await self.session.handle({"type": kind, "text": "make changes"})
        events = []
        async with asyncio.timeout(15):
            while (event := await self.events.get()).get("phase") != "idle":
                events.append(event)
                if event["type"] == "approval_required":
                    await self.session.handle({"type": "approval", "approval_id": event["approval_id"],
                                               "approved": approve})
        return events

    async def test_solo_can_read_its_changes_before_the_checkout_can(self):
        await self.send()
        self.assertIn("hello", self.result)
        self.assertEqual(self.visible, [False, False])
        self.assertEqual(self.path.read_text(), "hello")

    async def test_no_required_check_for_code_means_explicit_review(self):
        self.path = self.root / "module.py"
        events = await self.send()
        self.assertFalse(self.path.exists())
        self.assertIn("/apply", str(events))
        await self.send("apply_patch", approve=False)
        self.assertFalse(self.path.exists())
        await self.send("apply_patch")
        self.assertEqual(self.path.read_text(), "hello")

    async def test_unverified_patch_cannot_overwrite_later_user_edits(self):
        self.path = self.root / "module.py"
        await self.send()
        self.path.write_text("user")
        events = await self.send("apply_patch")
        self.assertEqual(self.path.read_text(), "user")
        self.assertTrue(any(e["type"] == "error" for e in events))
