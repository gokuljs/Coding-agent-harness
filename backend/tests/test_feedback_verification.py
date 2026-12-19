from pydantic_ai.messages import ModelResponse, ToolCallPart

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.state import Check, CheckResult
from coding_agent.replay import replay
from test_context_session import SessionCase, answer


class Fixture:
    def __init__(self, status):
        self.status = status
        self.calls = 0

    def checks(self, event, files):
        if event == "completion_requested":
            yield Check("tests", "pytest", frozenset({"app.py"}))

    async def run(self, check):
        self.calls += 1
        return CheckResult(self.status)


def write(value="broken"):
    return ModelResponse([ToolCallPart("write", {"path": "app.py", "content": value})])


class CompletionTests(SessionCase):
    async def test_read_only_turn_skips_checks(self):
        provider = Fixture("failed")
        engine = FeedbackEngine(self.root, providers=[provider])
        self.start(answer("Explanation"), feedback=engine)
        await self.send(type="prompt", text="explain")
        self.assertEqual(provider.calls, 0)
        self.assertIn("Explanation", str(self.events))

    async def test_missing_tool_and_denial_override_unsupported_completion(self):
        for reason in ("unavailable", "denied", "cancelled"):
            with self.subTest(reason=reason):
                self.events.clear()
                self.tape.clear()
                provider = Fixture(reason)
                engine = FeedbackEngine(self.root, providers=[provider])
                self.start(write(reason), answer("Looks good"), feedback=engine)
                await self.session.handle({"type": "prompt", "text": "edit"})
                await self.decision("write", approved=True)
                await self.session._task
                self.assertEqual(provider.calls, 1)
                self.assertNotIn("Looks good", str(self.events))
                self.assertIn("Unverified", str(self.events))
                self.assertIn(reason, str(self.events))
                await self.session.close()
                await replay(self.tape)

    async def test_changed_code_without_applicable_checks_is_unverified(self):
        self.start(write(), answer("Looks good"), feedback=FeedbackEngine(self.root))
        await self.session.handle({"type": "prompt", "text": "edit"})
        await self.decision("write", approved=True)
        await self.session._task
        self.assertIn("Unverified", str(self.events))
        self.assertNotIn("Looks good", str(self.events))

    async def test_stale_and_missing_results_cannot_support_completion(self):
        from coding_agent.feedback.verification import assess

        engine = FeedbackEngine(self.root)
        check = Check("tests", "pytest", frozenset({"app.py"}))
        self.assertEqual(assess(engine, {check}).action, "blocked")
        engine.state.finish(engine.state.begin(check), CheckResult("passed"))
        self.assertEqual(assess(engine, {check}).action, "pass")
        engine.state.change({"app.py"})
        self.assertEqual(assess(engine, {check}).action, "blocked")
