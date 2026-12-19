import tempfile
import unittest
from pathlib import Path

from coding_agent.feedback.engine import FeedbackEngine


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from coding_agent.feedback.providers.review import ReviewProvider

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.provider = ReviewProvider(self.root)
        self.engine = FeedbackEngine(self.root, providers=[self.provider])
        self.addAsyncCleanup(self.engine.close)
        self.engine.begin_turn()

    async def review(self):
        check, = await self.engine.dispatch("completion_requested")
        self.assertFalse(check.required)
        return self.engine.state.results[check]

    async def test_only_counts_net_changes_relative_to_original_workspace(self):
        user = self.root / "user.txt"
        user.write_text("existing user work")
        code = self.root / "api.py"
        code.write_text("original")
        args = {"path": "api.py"}
        await self.engine.before_tool("edit", args)
        code.write_text("agent edit")
        await self.engine.after_tool("edit", args, None, "ok")
        result = await self.review()
        self.assertIn("api.py", result.summary)
        self.assertNotIn("user.txt", repr(result))
        self.assertEqual(user.read_text(), "existing user work")
        await self.engine.before_tool("edit", args)
        code.write_text("original")
        await self.engine.after_tool("edit", args, None, "ok")
        self.assertIn("No net changes", (await self.review()).summary)

    async def test_guest_review_preserves_initial_upload_across_mutations(self):
        self.engine.state.environment = "microvm"
        path = self.root / "demo.py"
        path.write_text("initial")
        for content in ("first", "second"):
            await self.engine.before_tool("bash", {})
            path.write_text(content)
            await self.engine.dispatch("file_changed", ["demo.py"])
        result = await self.review()
        self.assertEqual(result.findings[0].code, "unplanned-change")
        self.assertEqual(path.read_text(), "second")
        self.engine.begin_turn()
        await self.engine.before_tool("edit", {"path": "demo.py"})
        path.write_text("initial")
        await self.engine.dispatch("file_changed", ["demo.py"])
        result = await self.review()
        self.assertFalse(result.findings)
        self.assertIn("modified demo.py", result.summary)
