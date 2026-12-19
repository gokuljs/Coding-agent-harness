import unittest

from pydantic_ai.messages import ModelResponse, ToolCallPart

from coding_agent.feedback.engine import FeedbackEngine
from test_context_session import SessionCase, answer


class MutationTests(SessionCase):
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
