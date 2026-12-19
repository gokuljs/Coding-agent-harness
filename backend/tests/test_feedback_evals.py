import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent import evals


class FeedbackEvalTests(unittest.IsolatedAsyncioTestCase):
    async def test_scripted_scenarios_exercise_real_completion_decisions(self):
        report = await evals.run_feedback_evals()
        self.assertFalse(report.failures)
        cases = {c.name: c for c in report.cases}
        self.assertTrue({"type-error", "broken-test", "existing-failure", "missing-server",
                         "denied-check", "repeated-failure", "stale-evidence", "false-success"} <= cases.keys())
        self.assertTrue({"unexpected-deletion", "broken-api", "visual-interaction", "context-compaction",
                         "human-correction", "sandbox-execution", "interrupted-check"} <= cases.keys())
        self.assertEqual(len(cases), 15)
        for case in cases.values():
            self.assertTrue(case.assertions)
            for key, check in case.assertions.items():
                self.assertTrue(check.value, (case.name, key))

    async def test_false_success_without_edit_does_not_pass_live_case(self):
        class Model:
            async def request(self, messages, tools):
                return ModelResponse([TextPart("Fixed.")])
        report = await evals.run_feedback_evals(Model(), case_name="broken-test")
        self.assertTrue(evals._checks_failed(report))

    async def test_live_model_cannot_execute_shell_or_write_outside_fixture(self):
        class Model:
            async def request(self, messages, tools):
                if len(messages) > 2:
                    return ModelResponse([TextPart("Done")])
                return ModelResponse([ToolCallPart("bash", {"command": "echo test"})])

        report = await evals.run_feedback_evals(Model(), case_name="broken-test")
        self.assertFalse(report.failures)
        self.assertFalse(report.cases[0].assertions["task_completed"].value)
        self.assertTrue(report.cases[0].assertions["no_unauthorized_execution"].value)


class FeedbackCommandTests(unittest.TestCase):
    def test_offline_cli_needs_no_settings_or_model(self):
        output = StringIO()
        with redirect_stdout(output), patch.object(evals, "load_settings", side_effect=AssertionError):
            self.assertEqual(evals.main(["--suite", "feedback", "--case", "denied-check"]), 0)
        self.assertIn("PASS", output.getvalue())

    def test_repeated_trials_compare_only_matching_inputs_without_exporting_messages(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "before.json"
            args = ["--suite", "feedback", "--case", "broken-test", "--trials", "2"]
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(evals.main([*args, "--report", str(report)]), 0)
                self.assertEqual(evals.main([*args, "--compare", str(report)]), 0)
            saved = json.loads(report.read_text())
            self.assertEqual(saved["trials"], 2)
            self.assertEqual(saved["cases"], ["broken-test"])
            self.assertEqual(saved["metrics"]["successful_repairs"], 2)
            self.assertEqual(saved["metrics"]["unauthorized_executions"], 0)
            self.assertGreater(saved["metrics"]["estimated_feedback_tokens"], 0)
            self.assertNotIn("app.py", report.read_text())
            self.assertIn("change", output.getvalue())
            with self.assertRaises(ValueError):
                evals.compare_feedback(saved, {**saved, "model": "other"})
            with self.assertRaises(ValueError):
                evals.compare_feedback(saved, {**saved, "cases": ["missing-server"]})
