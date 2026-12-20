"""Exercise the actual verification launcher and its task-scoped approvals."""

import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_agent.agent import AgentSession
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.permissions import TrustStore
from coding_agent.feedback.session import VerificationSession
from coding_agent.sandbox_status import monitor_sandboxes
from coding_agent.tools import WorkspaceTools


class VerificationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "repo"
        self.root.mkdir()
        self.trust = self.root.parent / "trust"
        self.events = asyncio.Queue()
        self.session = AgentSession(None, WorkspaceTools(self.root), self.events.put_nowait,
                                    trust=TrustStore(self.trust))
        self.addAsyncCleanup(self.session.close)
        self.session._in_turn = True
        self.engine = FeedbackEngine(self.root)
        self.checks = self.session.verification = VerificationSession(self.engine, self.session.approve_verification)
        self.argv = (sys._base_executable, "-IS", "-c",
                     'from pathlib import Path; p = Path("source"); print(p.read_text()); p.write_text("changed")')
        (self.root / "source").write_text("original")

    async def authorize(self, **choice):
        async with asyncio.timeout(10):
            pending = asyncio.create_task(self.checks.authorize(self.argv, self.root, ()))
            try:
                while (event := await self.events.get())["type"] != "approval_required":
                    pass
                await self.session.handle({"type": "approval", "approved": True,
                                           "approval_id": event["approval_id"], **choice})
                self.assertTrue(event.get("allow_all"))
                self.assertTrue(await pending)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def test_grant_covers_retries_and_does_not_persist_or_publish_checker_writes(self):
        await self.authorize(all=True)
        for i in range(2):
            if i:
                async with asyncio.timeout(3):
                    self.assertTrue(await self.checks.authorize(self.argv, self.root, ()))
            result = await self.checks.execute(self.argv, self.root)
            self.assertEqual(result.exit_code, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "original")
            self.assertEqual((self.root / "source").read_text(), "original")
        self.assertFalse(self.trust.exists())

    async def test_revocation_before_launch_invalidates_an_automatic_check(self):
        await self.authorize(all=True)
        await self.session.handle({"type": "approvals_off"})
        with self.assertRaises(PermissionError):
            await self.checks.execute(self.argv, self.root)

    async def test_trust_is_separate_and_does_not_disable_isolation(self):
        await self.authorize(trust=True)
        self.assertFalse(self.session._approve_all)
        self.assertTrue(self.trust.exists())
        self.assertEqual((await self.checks.execute(self.argv, self.root)).exit_code, 0)
        self.assertEqual((self.root / "source").read_text(), "original")
        await self.checks.end_task()
        with patch("coding_agent.native_sandbox.NativeSandbox.verify", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                await self.checks.authorize(self.argv, self.root, ())

    async def test_auto_approval_cannot_mask_a_failed_check_sandbox(self):
        self.session._set_approval_state(True)
        events = []
        with monitor_sandboxes(events.append), patch("coding_agent.native_sandbox.NativeSandbox.verify",
                                                     side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                await self.checks.authorize(self.argv, self.root, ())
            self.assertEqual([e["status"] for e in events], ["pending", "checking", "blocked"])
            await self.checks.end_task()
            self.assertEqual(events[-1]["status"], "pending")

    async def test_destructive_check_always_requires_an_individual_decision(self):
        self.argv = ("/bin/sh", "-c", "git reset --hard")
        self.session._set_approval_state(True)
        self.session.trust.grant(await self.checks._resolve(self.argv, self.root, ()))
        async with asyncio.timeout(4):
            pending = asyncio.create_task(self.checks.authorize(self.argv, self.root, ()))
            try:
                request = asyncio.create_task(self.events.get())
                while True:
                    await asyncio.wait((request, pending), return_when=asyncio.FIRST_COMPLETED)
                    self.assertFalse(pending.done(), "An automatic grant bypassed Git review")
                    event = request.result()
                    if event["type"] == "approval_required":
                        break
                    request = asyncio.create_task(self.events.get())
                self.assertFalse(event.get("allow_all"))
                self.assertNotEqual(event["name"], "verification")
                await self.session.handle({"type": "approval", "approved": False,
                                           "approval_id": event["approval_id"]})
                self.assertIsNone(await pending)
                self.assertTrue(self.session._approve_all)
            finally:
                pending.cancel()
                request.cancel()
                await asyncio.gather(request, pending, return_exceptions=True)

    async def test_revocation_while_rechecking_the_fingerprint_blocks_launch(self):
        resolve = self.checks._resolve
        calls = 0

        async def recheck(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                await self.session.handle({"type": "approvals_off"})
            return await resolve(*args)

        with patch.object(self.checks, "_resolve", recheck):
            await self.authorize(all=True)
            with self.assertRaises(PermissionError):
                await self.checks.execute(self.argv, self.root)
