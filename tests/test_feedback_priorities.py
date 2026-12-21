from pathlib import Path
from unittest import TestCase

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.formatting import summary
from coding_agent.feedback.inspection import inspect_feedback
from coding_agent.feedback.state import Check, CheckResult, Finding


class FeedbackPriorityTests(TestCase):
    def setUp(self):
        self.engine = FeedbackEngine(Path.cwd())

    def record(self, name, status, findings=(), detail=""):
        run = self.engine.state.begin(Check(name, "v1", frozenset()))
        self.engine.state.finish(run, CheckResult(status, findings, detail))

    def test_review_warnings_cannot_hide_failures_or_unavailable_tools(self):
        warnings = tuple(Finding("app.py", "Review debug output.", "debug-output", line=i, severity="warning")
                         for i in range(1, 50))
        self.record("review", "passed", warnings)
        self.record("lsp:app.py", "unavailable", detail="Missing language server")
        self.record("lint:python:.", "failed", detail="No module named ruff")
        self.record("tests:python:.", "failed", (Finding("test.py", "Expected 42", "pytest", symbol="test_edit"),))

        for view, text in (("summary", summary(self.engine)),
                           ("diagnostics", inspect_feedback(self.engine, "diagnostics"))):
            with self.subTest(view=view):
                for message in ("test_edit", "Expected 42", "No module named ruff", "Missing language server"):
                    self.assertIn(message, text)
                self.assertLess(text.index("Expected 42"), text.index("No module named ruff"))
                self.assertLess(text.index("No module named ruff"), text.index("Missing language server"))
                self.assertLess(text.index("Missing language server"), text.index("debug-output"))
                self.assertLess(text.count("debug-output"), len(warnings))

    def test_diagnostics_show_redacted_reasons_only_for_current_unsuccessful_checks(self):
        self.record("old", "failed", detail="superseded")
        self.engine.state.change({"app.py"})
        self.record("review", "passed", detail="added app.py")
        self.record("tests", "unknown", detail="No tests discovered.\npassword=example123")

        text = inspect_feedback(self.engine, "diagnostics")

        self.assertIn("No tests discovered.", text)
        self.assertNotIn("example123", text)
        self.assertNotIn("superseded", text)
        self.assertNotIn("added app.py", text)
