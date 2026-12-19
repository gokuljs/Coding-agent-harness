import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from coding_agent.agent import AgentSession
from coding_agent.feedback.permissions import TrustStore, VerificationCommand
from coding_agent.tools import WorkspaceTools
from test_context_session import SessionCase


class ApprovalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "app"
        self.root.mkdir()
        self.store = TrustStore(self.root.parent / "grants")
        self.events = asyncio.Queue()
        self.tape = []
        self.session = AgentSession(Mock(), WorkspaceTools(self.root), self.events.put_nowait,
                                    trust=self.store, observe=lambda k, d: self.tape.append((k, d)))
        self.addAsyncCleanup(self.session.close)

    def command(self):
        return VerificationCommand.local(self.root, ("echo", "private-script"), self.root)

    async def decide(self, approved, trust=False, mutate=False):
        task = asyncio.create_task(self.session.approve_verification(self.command))
        while True:
            event = await asyncio.wait_for(self.events.get(), 1)
            if event["type"] == "approval_required":
                break
        self.assertEqual(event["name"], "verification")
        self.assertIn("echo private-script", event["details"])
        if mutate:
            (self.root / "package.json").write_text("{}")
        await self.session.handle({"type": "approval", "approval_id": event["approval_id"],
                                   "approved": approved, "trust": trust})
        return await task

    async def test_allow_once_and_persistent_trust_are_distinct_and_private(self):
        self.assertTrue(await self.decide(True))
        self.assertFalse(self.store.trusted(self.command()))
        self.assertTrue(await self.decide(True, trust=True))
        self.assertTrue(self.store.trusted(self.command()))
        self.assertTrue(await asyncio.wait_for(self.session.approve_verification(self.command), 1))
        self.assertNotIn("private-script", repr(self.tape))
        self.assertNotIn("approval_required", repr(self.tape))

    async def test_changed_script_denial_and_expiry_never_grant(self):
        self.assertFalse(await self.decide(True, trust=True, mutate=True))
        self.assertFalse(await self.decide(False, trust=True))
        self.session._approval_timeout = 0.001
        async def guest_request():
            return VerificationCommand(str(self.root), ("pytest",), "/app", "microvm", "v1", "digest")
        self.assertFalse(await self.session.approve_verification(guest_request))
        self.assertFalse(self.store.trusted(self.command()))



class TrustReviewTests(SessionCase):
    async def test_review_and_revoke_use_only_local_state(self):
        with tempfile.TemporaryDirectory() as directory:
            store = TrustStore(Path(directory))
            self.start(trust=store)
            command = VerificationCommand.local(self.root, ["echo", "hello"], self.root)
            store.grant(command)
            await self.send(type="command", name="trust")
            self.assertIn(command.fingerprint[:12], str(self.events))
            self.assertIn("local", str(self.events))
            await self.send(type="command", name="trust", argument=f"revoke {command.fingerprint[:12]}")
            self.assertFalse(store.trusted(command))
            pending = asyncio.create_task(self.session.approve_verification(lambda: command))
            await self.decision("verification")
            self.assertFalse(await pending)
            self.model.request.assert_not_awaited()
            self.assertNotIn("hello", str(self.tape))
