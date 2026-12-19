import asyncio
from types import SimpleNamespace

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.permissions import VerificationCommand
from coding_agent.feedback.state import Check, CheckResult
from test_context_session import SessionCase, answer


class ManualTests(SessionCase):
    def setUp(self):
        super().setUp()
        provider = SimpleNamespace(checks=self.checks, run=self.run_check)
        self.engine = FeedbackEngine(self.root, providers=[provider])
        self.check = Check("tests", "suite", frozenset({"app.py"}))
        self.started = asyncio.Event()
        self.finished = asyncio.Event()
        self.start(answer("ok"), feedback=self.engine)
        self.wait = False
        (self.root / "pyproject.toml").touch()

    def checks(self, event, files):
        if event == "completion_requested" and "pyproject.toml" in files:
            yield self.check

    async def run_check(self, check):
        if not await self.session.approve_verification(
            lambda: VerificationCommand.local(self.root, ("echo", "ok"), self.root)
        ):
            return CheckResult("denied")
        self.started.set()
        try:
            if self.wait:
                await asyncio.Event().wait()
            return CheckResult("passed")
        finally:
            self.finished.set()

    async def test_manual_runs_recheck_with_approval_and_respect_denial(self):
        for approved, status in ((False, "denied"), (True, "passed")):
            await self.session.handle({"type": "command", "name": "verify"})
            self.assertIsNotNone(self.session._task)
            await self.decision("verification", approved=approved)
            await self.session._task
            self.assertEqual(self.engine.state.results[self.check].status, status)
        self.model.request.assert_not_awaited()
        self.assertFalse(self.tape)

    async def test_cancel_waits_for_cleanup_and_keeps_the_composer_usable(self):
        self.wait = True
        await self.session.handle({"type": "command", "name": "verify"})
        self.assertIsNotNone(self.session._task)
        await self.decision("verification", approved=True)
        await asyncio.wait_for(self.started.wait(), 1)
        await self.send(type="cancel_verification")
        self.assertTrue(self.finished.is_set())
        self.assertEqual(self.engine.state.results[self.check].status, "cancelled")
        await self.send(type="prompt", text="continue")
        self.assertEqual(self.model.request.await_count, 1)

    async def test_interrupt_cancels_queued_baselines_and_automatic_rechecks(self):
        other = Check("lint", "ruff", self.check.files)
        calls = []

        async def run(check):
            calls.append(check)
            if len(calls) == 1:
                self.started.set()
                await asyncio.Event().wait()
            return CheckResult("passed")

        self.engine.providers = [
            SimpleNamespace(checks=lambda event, files: [self.check], run=run),
            SimpleNamespace(checks=lambda event, files: [other], run=run),
        ]
        arguments = {"path": "app.py"}
        task = asyncio.create_task(self.engine.before_tool("edit", arguments))
        await asyncio.wait_for(self.started.wait(), 1)
        await self.send(type="cancel_verification")
        await asyncio.wait_for(task, 1)
        await self.engine.after_tool("edit", arguments, None, "saved")
        await self.engine.finish_batch()
        await self.engine.dispatch("completion_requested")
        self.assertEqual(calls, [self.check])
        self.assertEqual(self.engine.state.changed_files, self.check.files)
        for check in (self.check, other):
            self.assertEqual(self.engine.state.results[check].status, "cancelled")

        await self.send(type="command", name="verify")
        self.assertEqual(calls, [self.check, self.check, other])
        self.assertEqual(self.engine.state.results[other].status, "passed")

    async def test_interrupt_baseline_keeps_the_parent_tool_alive(self):
        self.wait = True
        self.engine.providers[0].checks = lambda event, files: [self.check]
        task = asyncio.create_task(self.engine.before_tool("edit", {"path": "app.py"}))
        await self.decision("verification", approved=True)
        await asyncio.wait_for(self.started.wait(), 1)
        await self.session.handle({"type": "cancel_verification"})
        self.assertTrue(self.finished.is_set())
        self.assertIn("pyproject.toml", await task)
        self.assertEqual(self.engine.baselines[self.check].status, "cancelled")
