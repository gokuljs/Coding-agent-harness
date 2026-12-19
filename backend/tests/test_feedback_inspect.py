from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.state import Check, CheckResult, Finding
from test_context_session import SessionCase


class InspectTests(SessionCase):
    async def test_empty_checks_and_available_providers_are_local_commands(self):
        engine = FeedbackEngine(self.root)
        self.start(feedback=engine)
        (self.root / "pyproject.toml").touch()
        await self.send(type="command", name="feedback")
        self.assertIn("python", self.events[-1]["text"])
        self.assertIn("tests", self.events[-1]["text"])
        await self.send(type="command", name="checks")
        self.assertIn("No checks", self.events[-1]["text"])
        await self.send(type="command", name="diagnostics")
        self.assertIn("No current diagnostics", self.events[-1]["text"])
        self.model.request.assert_not_awaited()
        self.assertFalse(self.tape)

    async def test_history_and_current_diagnostics_are_distinct(self):
        engine = FeedbackEngine(self.root)
        self.start(feedback=engine)
        check = Check("lsp:app.py", "pyright", frozenset({"app.py"}))
        run = engine.state.begin(check)
        await self.send(type="command", name="checks")
        self.assertIn("running", self.events[-1]["text"])
        engine.state.finish(run, CheckResult("failed", (Finding("app.py", "Not defined"),)))
        await self.send(type="command", name="diagnostics")
        self.assertIn("Not defined", self.events[-1]["text"])
        engine.state.change({"app.py"})
        await self.send(type="command", name="checks")
        self.assertIn("stale", self.events[-1]["text"])
        self.assertIn("failed", self.events[-1]["text"])
        await self.send(type="command", name="diagnostics")
        self.assertNotIn("Not defined", self.events[-1]["text"])
