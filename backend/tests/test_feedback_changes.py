from pydantic_ai.messages import ModelResponse, ToolCallPart

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.state import Check, CheckResult
from test_context_session import SessionCase, answer


class MutationTests(SessionCase):
    async def test_only_the_active_recording_is_excluded_from_shell_changes(self):
        engine = FeedbackEngine(self.root)
        engine.recording_path = "session.partial"
        before = await engine.before_tool("bash", {})
        (self.root / "session.partial").touch()
        (self.root / "project.partial").touch()
        await engine.after_tool("bash", {}, before, "done")
        self.assertEqual(engine.state.changed_files, {"project.partial"})

    async def test_file_and_failing_shell_changes_are_tracked_after_approval(self):
        engine = FeedbackEngine(self.root)
        self.start(ModelResponse([
            ToolCallPart("write", {"path": "a.txt", "content": "first"}),
            ToolCallPart("bash", {"command": "printf changed > b.txt; exit 3"}),
            ToolCallPart("write", {"path": "denied.txt", "content": "denied"}),
        ]), answer("done"), feedback=engine)
        await self.session.handle({"type": "prompt", "text": "edit"})
        await self.decision("write", approved=True)
        await self.decision("bash", approved=True)
        await self.decision("write", approved=False)
        await self.session._task
        self.assertEqual(engine.state.changed_files, {"a.txt", "b.txt"})
        self.assertEqual(engine.state.revision, 2)
        await self.session.close()

    async def test_guest_changes_come_from_remote_metadata(self):
        engine = FeedbackEngine(self.root, "microvm")
        before = await engine.before_tool("bash", {})
        class GuestResult:
            changes = [{"status": "modified", "path": "guest.py"}]
        await engine.after_tool("bash", {}, before, GuestResult())
        self.assertEqual(engine.state.changed_files, {"guest.py"})
        self.assertFalse((self.root / "guest.py").exists())

    async def test_late_local_write_is_detected_even_when_the_tool_itself_changed_nothing(self):
        engine = FeedbackEngine(self.root)
        self.start(answer("done"), feedback=engine)
        before = await engine.before_tool("service", {})
        await engine.after_tool("service", {}, before, "ready")
        self.assertFalse(engine.state.changed_files)
        (self.root / "late.py").touch()
        self.assertEqual((await self.session._verify_completion()).action, "unverified")
        self.assertEqual(engine.state.changed_files, {"late.py"})

    async def test_a_check_that_changes_its_own_input_cannot_certify_it(self):
        source = self.root / "app.py"

        class Writer:
            def checks(self, event, files):
                if event == "completion_requested":
                    yield Check("tests", "pytest", frozenset({"app.py"}))

            async def run(self, check):
                source.write_text("unverified")
                return CheckResult("passed")

        engine = FeedbackEngine(self.root, providers=[Writer()])
        self.start(answer("done"), feedback=engine)
        before = await engine.before_tool("write", {"path": "app.py"})
        source.write_text("edited")
        await engine.after_tool("write", {"path": "app.py"}, before, "done")
        self.assertEqual((await self.session._verify_completion()).action, "unverified")
        self.assertEqual(engine.state.revision, 2)

    async def test_explicit_write_is_tracked_even_under_an_ignored_directory(self):
        engine = FeedbackEngine(self.root)
        target = self.root / "target" / "source.py"
        target.parent.mkdir()
        arguments = {"path": "target/source.py"}
        before = await engine.before_tool("write", arguments)
        target.touch()
        await engine.after_tool("write", arguments, before, "done")
        self.assertEqual(engine.state.changed_files, {"target/source.py"})
