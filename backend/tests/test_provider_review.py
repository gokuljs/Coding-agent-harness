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

    async def test_warns_of_removed_test_weakened_assertion_and_new_debug_output(self):
        removed = self.root / "test_x.py"
        removed.write_text("def test_a():\n    assert True")
        changed = self.root / "test_y.py"
        changed.write_text("def test_b():\n    assert result == 401")
        before = await self.engine.before_tool("bash", {})
        removed.unlink()
        changed.write_text("def test_b():\n    print(result)\n    assert True")
        await self.engine.after_tool("bash", {}, before, "ok")
        report = await self.review()
        self.assertTrue({"removed-test", "weakened-assertion", "debug-output"} <= {f.code for f in report.findings})
        self.assertEqual(next(f.line for f in report.findings if f.code == "debug-output"), 2)
        self.assertFalse(removed.exists())

    async def test_reviews_only_new_sensitive_values_and_never_returns_source(self):
        file = self.root / "settings.py"
        file.write_text('password = "already-private"\n')
        await self.engine.before_tool("edit", {"path": "settings.py"})
        file.write_text('password = "already-private"\napi_key = "fake-private-token"')
        await self.engine.dispatch("file_changed", ["settings.py"])
        result = await self.review()
        self.assertNotIn("fake-private-token", repr(result))
        self.assertNotIn("already-private", repr(self.provider.original))
        finding, = result.findings
        self.assertEqual((finding.code, finding.line), ("sensitive-value", 2))

    async def test_repeated_tool_errors_are_grouped_without_echoing_content(self):
        self.engine.on_tool("bash", "failed", "private details")
        self.engine.on_tool("edit", "success", "edited api.py")
        self.engine.on_tool("bash", "failed", "private details")
        self.assertIn("different", self.engine.notices[-1])
        self.assertNotIn("private details", repr(self.engine.notices))

    async def test_persistent_failures_and_alternation_are_distinct_from_progress(self):
        from coding_agent.feedback.state import Check, CheckResult, Finding, Run

        check = Check("tests:python:.", "definition", frozenset({"test.py"}))

        def observe(revision, *symbols):
            run = Run(str(self.root), "local", check, revision)
            issues = tuple(Finding("test.py", "bad", symbol=s) for s in symbols)
            return self.provider.on_result(run, CheckResult("failed" if symbols else "passed", issues))

        self.assertIsNone(observe(1, "a", "b"))
        self.assertIsNone(observe(2, "b"))
        self.assertIsNone(observe(3))
        self.assertIsNone(observe(4, "a"))
        self.assertIn("same", observe(5, "a"))
        self.assertIsNone(observe(6, "b"))
        self.assertIn("alternating", observe(7, "a"))
        self.engine.begin_turn()
        self.assertIsNone(observe(8, "a"))

    async def test_budget_notice_only_when_failures_persist(self):
        self.assertIsNone(self.provider.on_budget(2))
        self.engine.on_tool("edit", "failed", "no unique match")
        self.assertIsNone(self.provider.on_budget(30))
        self.assertIn("2", self.provider.on_budget(2))
        self.engine.on_budget(2)
        self.assertIn("2 model calls", self.engine.notices[-1])
