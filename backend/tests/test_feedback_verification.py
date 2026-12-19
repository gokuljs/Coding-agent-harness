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
    async def test_disabling_verification_cannot_approve_a_success_claim(self):
        (self.root / ".cipher").mkdir()
        (self.root / ".cipher/feedback.toml").write_text("[verification]\nenabled=false")
        provider = Fixture("passed")
        engine = FeedbackEngine(self.root, providers=[provider])
        self.start(write(), answer("Everything passed"), feedback=engine)
        await self.session.handle({"type": "prompt", "text": "edit"})
        await self.decision("write", approved=True)
        await self.session._task
        self.assertNotIn("Everything passed", str(self.events))
        self.assertIn("Unverified", str(self.events))
        self.assertIn("disabled", str(self.events))
        self.assertEqual(provider.calls, 0)
        await self.send(type="command", name="verify")
        self.assertEqual(provider.calls, 0)

    def test_one_checked_package_cannot_cover_an_unchecked_source_file(self):
        from coding_agent.feedback.verification import assess

        engine = FeedbackEngine(self.root)
        engine.state.change({"app.py", "loose.js", "README.md"})
        check = Check("tests", "pytest", frozenset({"app.py"}))
        engine.state.finish(engine.state.begin(check), CheckResult("passed"))
        self.assertEqual(assess(engine, {check}).action, "unverified")

    def test_baseline_errors_on_edited_code_still_block_completion(self):
        from coding_agent.feedback.state import Finding
        from coding_agent.feedback.verification import assess

        engine = FeedbackEngine(self.root)
        engine.state.change({"app.py"})
        check = Check("lint", "lint", frozenset({"app.py"}))
        for path, action in (("app.py", "blocked"), ("other.py", "pass")):
            existing = CheckResult("failed", (Finding(path, "bad reference"),))
            engine.baselines[check] = existing
            engine.state.finish(engine.state.begin(check), existing)
            self.assertEqual(assess(engine, {check}).action, action)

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


class RepairTests(SessionCase):
    async def exercise(self, success, *, max_calls=40):
        provider = Fixture("failed")
        engine = FeedbackEngine(self.root, providers=[provider])
        read = ModelResponse([ToolCallPart("read", {"path": "app.py"})])
        self.start(
            write(), answer("False success"), read, read,
            write("one"), answer("False success"),
            write("two"), answer("False success"),
            write("three"), answer("Final answer"),
            feedback=engine, max_model_calls=max_calls,
        )
        await self.session.handle({"type": "prompt", "text": "fix"})
        for attempt in range(4):
            if max_calls < 10 and attempt > 0:
                break
            await self.decision("write", approved=True)
            if success and attempt == 3:
                provider.status = "passed"
        await self.session._task
        self.assertNotIn("False success", str(self.events))
        if max_calls >= 10:
            self.assertEqual(engine.repair_attempts, 3)
            self.assertEqual(provider.calls, 4)
            self.assertIn("Repair", str(self.model.request.await_args_list[2]))
            await self.session.close()
            await replay(self.tape)

    async def test_third_correction_can_still_pass(self):
        await self.exercise(True)
        self.assertIn("Final answer", str(self.events))

    async def test_third_failed_repair_stops_the_run(self):
        await self.exercise(False)
        self.assertNotIn("Final answer", str(self.events))
        self.assertIn("3 repair attempts", str(self.events))

    async def test_model_call_limit_also_applies_during_recovery(self):
        await self.exercise(False, max_calls=3)
        self.assertEqual(self.model.request.await_count, 3)
        self.assertIn("3 model calls", str(self.events))

    async def test_steering_before_another_repair_preserves_the_instruction(self):
        provider = Fixture("failed")
        engine = FeedbackEngine(self.root, providers=[provider])
        self.start(write(), answer("Premature"), write("one"), answer("Now ready"), feedback=engine)
        await self.session.handle({"type": "prompt", "text": "fix"})
        await self.decision("write", approved=True)
        await self.decision("write", approved=True)
        provider.status = "passed"
        await self.session.handle({"type": "steer", "text": "keep the tests"})
        await self.session._task
        self.assertIn("keep the tests", str(self.model.request.await_args))
        self.assertEqual(engine.repair_attempts, 1)
        self.assertIn("Now ready", str(self.events))
