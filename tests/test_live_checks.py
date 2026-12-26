"""Report the current verification result without revealing checker output."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from coding_agent.feedback.state import Check, CheckResult
from coding_agent.tools import WorkspaceTools
from coding_agent.worker import create_session


class LiveChecks(IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.events = []
        session = create_session(object(), WorkspaceTools(root), self.events.append)
        self.addAsyncCleanup(session.close)
        self.feedback = session.feedback
        self.check = Check("tests:private-path", "private-command", frozenset())

    async def test_a_later_pass_does_not_hide_a_required_failure_or_expose_details(self):
        other = Check("build:private-project", "private-build", frozenset())

        async def run(check):
            if check == self.check:
                return CheckResult("failed", summary="private-failure", duration_ms=13)
            return CheckResult("passed", duration_ms=24)

        self.feedback.providers = [SimpleNamespace(checks=lambda *_: [self.check, other], run=run)]
        await self.feedback.dispatch("completion_requested")
        self.assertEqual([(e["name"], e["status"]) for e in self.events], [
            ("tests", "running"), ("tests", "failed"), ("build", "running"), ("tests", "failed"),
        ])
        self.assertEqual(self.events[-1]["duration_ms"], 13)
        self.assertNotIn("private-", str(self.events))

    async def test_cancelling_an_active_check_updates_progress(self):
        started = asyncio.Event()

        async def run(check):
            started.set()
            await asyncio.Event().wait()

        self.feedback.providers = [SimpleNamespace(checks=lambda *_: [self.check], run=run)]
        async with asyncio.timeout(2):
            pending = asyncio.create_task(self.feedback.dispatch("completion_requested"))
            await started.wait()
            await self.feedback.cancel()
            await pending
        self.assertEqual([e["status"] for e in self.events], ["running", "cancelled"])
