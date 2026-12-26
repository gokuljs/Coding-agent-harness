"""A successful action is never enough to publish a Local prompt."""
import asyncio
import os
from contextlib import asynccontextmanager
from unittest.mock import patch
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
        self.published = []
        self.session.on_publication = lambda *event: self.published.append(event)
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

    async def test_saved_chat_creates_only_new_unverified_files_automatically(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        self.path = self.root / "new.py"
        self.session.restore_proposal("9" * 32)
        events = await self.send()
        self.assertEqual(self.path.read_text(), "hello")
        self.assertIn("Unverified", str(events))
        self.assertEqual(self.session.result.files_modified, 1)
        self.assertIsNone(self.session.proposal)
        self.assertEqual(self.published[-1][1], "applied")
        self.assertFalse(self.published[-1][-1])

    async def test_revoking_approval_while_waiting_for_another_writer_keeps_the_proposal(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        self.session.restore_proposal("8" * 32)
        self.session._set_approval_state(True)

        @asynccontextmanager
        async def delayed_lock(root):
            self.session._set_approval_state(False)
            yield

        with (patch("coding_agent.session_store.publication_lock", delayed_lock),
              patch("coding_agent.recovery.mark_applying") as mark):
            await self.send()
        mark.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assertIsNotNone(self.session.proposal)
        self.assertEqual(self.session.result.error_type, "PublicationFailed")

    async def test_reopen_saved_proposal_and_review_it_before_applying(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        key = "7" * 32
        self.path = self.root / "module.py"
        self.path.write_text("existing")
        self.session.restore_proposal(key)
        await self.send()
        self.assertEqual(self.path.read_text(), "existing")
        await self.session.close()
        self.session = AgentSession(self, WorkspaceTools(self.root), self.events.put_nowait,
                                    feedback=FeedbackEngine(self.root))
        self.addAsyncCleanup(self.session.close)
        self.session.restore_proposal(key)
        self.assertIn("hello", self.session.proposal.preview)
        await self.send("apply_patch", approve=False)
        self.assertEqual(self.path.read_text(), "existing")
        await self.send("apply_patch")
        self.assertEqual(self.path.read_text(), "hello")
        self.session.restore_proposal(key)
        self.assertIsNone(self.session.proposal)

    async def test_no_required_check_for_code_means_explicit_review(self):
        self.path = self.root / "module.py"
        events = await self.send()
        self.assertFalse(self.path.exists())
        self.assertIn("/apply", str(events))
        self.assertEqual(self.published[-1][1], "review")
        await self.send("apply_patch", approve=False)
        self.assertEqual(self.published[-1][1], "denied")
        self.assertFalse(self.path.exists())
        await self.send("apply_patch")
        _, state, changes, verified = self.published[-1]
        self.assertEqual((state, changes[0].path, verified), ("applied", "module.py", False))
        self.assertEqual(self.path.read_text(), "hello")

    async def test_unverified_patch_cannot_overwrite_later_user_edits(self):
        self.path = self.root / "module.py"
        await self.send()
        self.path.write_text("user")
        events = await self.send("apply_patch")
        self.assertEqual(self.path.read_text(), "user")
        self.assertTrue(any(e["type"] == "error" for e in events))

    async def test_turning_off_a_grant_before_publication_restores_review(self):
        self.session._set_approval_state(True)
        request = self.request

        async def revoke(messages, tools):
            result = await request(messages, tools)
            if self.calls == 2:
                await self.session.handle({"type": "approvals_off"})
            return result

        self.request = revoke
        events = await self.send(approve=False)
        self.assertFalse(self.path.exists())
        self.assertIn("apply_changes", [e.get("name") for e in events])

    async def test_steering_during_final_review_returns_to_the_model(self):
        self.path.write_text("before")
        await self.session.handle({"type": "prompt", "text": "edit"})
        answers = []
        async with asyncio.timeout(15):
            while (event := await self.events.get()).get("phase") != "idle":
                if event.get("role") == "assistant":
                    answers.append(event["text"])
                if event["type"] == "approval_required":
                    if event["name"] == "apply_changes" and self.calls == 3:
                        await self.session.handle({"type": "steer", "text": "check this again"})
                    else:
                        await self.session.handle({"type": "approval", "approval_id": event["approval_id"],
                                                   "approved": True})
        self.assertEqual(self.calls, 4)
        self.assertEqual(answers, ["done"])
        self.assertEqual(self.path.read_text(), "hello")
