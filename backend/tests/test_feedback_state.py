import unittest

from coding_agent.feedback.state import Check, CheckResult, Evidence, Finding


class EvidenceTests(unittest.TestCase):
    def test_old_runs_cannot_replace_fresh_results_or_move_between_workspaces(self):
        state = Evidence("/app", "local")
        tests = Check("tests", "pytest", frozenset({"src/app.py"}))
        other = Check("tests:ui", "bun test", frozenset({"ui/index.ts"}))
        run = state.begin(tests)
        ui = state.begin(other)
        state.change({"src/app.py"})
        self.assertEqual(state.results[tests].status, "stale")
        self.assertTrue(state.finish(ui, CheckResult("passed")))
        new = state.begin(tests)
        self.assertTrue(state.finish(new, CheckResult("failed", (Finding("src/app.py", "error"),))))
        self.assertFalse(state.finish(run, CheckResult("passed")))
        self.assertEqual(state.results[tests].status, "failed")
        self.assertEqual(new.revision, 1)
        for workspace, environment in (("/b", "local"), ("/app", "microvm")):
            second = Evidence(workspace, environment)
            second.begin(tests)
            self.assertFalse(second.finish(run, CheckResult("passed")))
        self.assertNotIn(Check("tests", "new command", tests.files), state.results)

    def test_workspace_checks_are_invalidated_and_a_retry_supersedes_earlier_work(self):
        state = Evidence("/app", "microvm")
        check = Check("build", "make", frozenset())
        old = state.begin(check)
        current = state.begin(check)
        self.assertFalse(state.finish(old, CheckResult("passed")))
        self.assertTrue(state.finish(current, CheckResult("passed")))
        state.change({"new.txt"})
        self.assertEqual(state.results[check].status, "stale")
        self.assertEqual(state.history[-1][1].status, "passed")
