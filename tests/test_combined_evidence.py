import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.state import Check, CheckResult, Finding
from coding_agent.feedback.verification import assess


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.engine = FeedbackEngine(self.root)
        self.check = Check("tests", "v1", frozenset({"app.py", "old.py"}))
        self.existing = Finding("old.py", "fails", symbol="test_old")
        before = CheckResult("failed", (self.existing,))
        self.engine.baselines[self.check] = before
        self.engine.state.results[self.check] = before

    def test_allow_only_matched_existing_failures_in_untouched_files(self):
        self.engine.state.changed_files = {"app.py"}
        verdict = assess(self.engine, {self.check})
        self.assertEqual(verdict.action, "pass")
        self.assertIn("old.py", verdict.detail)
        self.assertIn("test_old", verdict.detail)
        self.engine.state.changed_files.add("old.py")
        self.assertEqual(assess(self.engine, {self.check}).action, "blocked")
        self.engine.state.changed_files.remove("old.py")
        self.engine.state.results[self.check] = CheckResult("failed", (self.existing, self.existing))
        self.assertEqual(assess(self.engine, {self.check}).action, "blocked")
        self.engine.baselines.clear()
        self.assertEqual(assess(self.engine, {self.check}).action, "blocked")

    def test_only_uncovered_files_allow_an_unverified_write(self):
        self.engine.state.changed_files = {"app.py", "extra.go"}
        self.assertTrue(assess(self.engine, set()).no_applicable_check)
        self.engine.state.results[self.check] = CheckResult("passed")
        self.assertTrue(assess(self.engine, {self.check}).no_applicable_check)
        for status in ("stale", "denied", "unavailable", "cancelled", "skipped", "failed", "running", "pending"):
            with self.subTest(status=status):
                self.engine.state.results[self.check] = CheckResult(status)
                verdict = assess(self.engine, {self.check})
                self.assertFalse(verdict.no_applicable_check)
                self.assertNotEqual(verdict.action, "pass")
        self.engine.state.results.clear()
        self.assertFalse(assess(self.engine, {self.check}).no_applicable_check)

    def test_unsupported_sources_cannot_pass_without_a_required_check(self):
        for name in ("start.sh", "Main.java", "Dockerfile", "script", "app.ts"):
            with self.subTest(name=name):
                self.engine.state.changed_files = {name}
                verdict = assess(self.engine, set())
                self.assertEqual(verdict.action, "unverified")
                self.assertIn(name, verdict.detail)
