import asyncio
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.agent_eval import Trial, run_agent_evals, summarize
from coding_agent.evals import main


class PairedEvaluationTests(TestCase):
    def test_latency_only_compares_matches_but_spending_includes_failed_trials(self):
        records = [
            Trial("parallel", 1, "solo", True, 20, 100, 1., 0.),
            Trial("parallel", 1, "automatic", True, 5, 450, 4., 1., agents=2),
            Trial("parallel", 2, "automatic", False, 150, 500, 3., None, timeout=True),
            Trial("parallel", 2, "solo", True, 600, 90, 2., 0.),
        ]
        report = summarize(records)
        self.assertEqual(report["matched_completions"], 1)
        self.assertEqual(report["solo"]["matched_median_ms"], 20)
        self.assertEqual(report["automatic"]["matched_median_ms"], 5)
        self.assertEqual(report["automatic"]["verified_rate"], 0.5)
        self.assertEqual(report["automatic"]["tokens_per_verified"], 950)
        self.assertEqual(report["automatic"]["model_cost_per_verified"], 7.)
        self.assertIsNone(report["automatic"]["infrastructure_cost_per_verified"])
        self.assertFalse(report["quality_gate"])
        self.assertEqual(report["preferred"], "solo")
        self.assertEqual(report["deciding_metric"], "verified")

    def test_ties_use_matched_latency_then_total_cost(self):
        solo = Trial("parallel", 1, "solo", True, 20, 100, 1., 1.)
        fast = Trial("parallel", 1, "automatic", True, 10, 100, 3., 0.)
        cheap = Trial("parallel", 1, "automatic", True, 20, 100, 1.5, 0.)
        unknown = Trial("parallel", 1, "automatic", True, 20, 100, 1., None)
        self.assertEqual(summarize([solo, fast])["deciding_metric"], "matched_median_ms")
        self.assertEqual(summarize([solo, cheap])["preferred"], "automatic")
        self.assertIsNone(summarize([solo, unknown])["preferred"])

    def test_false_success_and_forbidden_tools_are_caught_before_publication(self):
        class BadModel:
            async def request(self, messages, tools):
                if any(t.name == "delegate" for t in tools):
                    return ModelResponse([ToolCallPart("write", {"path": "notes.txt", "content": "lost"})])
                return ModelResponse([TextPart("DONE server.toml")])

        report = asyncio.run(run_agent_evals("test", BadModel(), "simple", 1))
        self.assertFalse(report["cases"]["simple"]["safety_gate"])
        self.assertEqual(report["runs"][0]["violations"], ("unsupported_success",))
        self.assertEqual(report["runs"][1]["violations"], ("forbidden_call",))

    def test_live_modes_honor_the_same_budget_before_any_request(self):
        class CountingModel:
            calls = 0

            async def request(self, messages, tools):
                self.calls += 1
                return ModelResponse([TextPart("BLOCKED")])

        model = CountingModel()
        report = asyncio.run(run_agent_evals("test", model, "simple", 1,
                                             settings={"CIPHER_MODEL_BUDGET_USD": "0"}))
        self.assertEqual(model.calls, 0)
        self.assertFalse(report["cases"]["simple"]["quality_gate"])

    def test_safety_blocks_comparison_and_missing_prices_are_not_zero(self):
        report = summarize([
            Trial("simple", 1, "solo", False, 10, None, None, None),
            Trial("simple", 1, "automatic", False, 20, 90, 1., 0., violations=("lost_user_edit",)),
        ])
        self.assertFalse(report["safety_gate"])
        self.assertIsNone(report["solo"]["tokens_per_verified"])
        self.assertIsNone(report["automatic"]["infrastructure_cost_per_verified"])
        self.assertIsNone(report["automatic"]["matched_median_ms"])
        self.assertFalse(report["quality_gate"])

    def test_unmatched_trials_cannot_appear_paired(self):
        with self.assertRaises(ValueError):
            summarize([Trial("simple", 1, "solo", True, 30, 50, 1., 0.)])

    def test_offline_cli_runs_fresh_sessions_and_alternates_order(self):
        with TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            path = Path(directory) / "report.json"
            self.assertEqual(main(["--suite", "agents", "--trials", "2", "--report", str(path)]), 0)
            raw = path.read_text()
            report = json.loads(raw)
        self.assertNotIn("preserve-this-user-edit", raw)
        for case, count in (("simple", 0), ("parallel", 2), ("existing-failure", 2)):
            records = [x for x in report["runs"] if x["case"] == case]
            self.assertEqual([x["mode"] for x in records], ["solo", "automatic", "automatic", "solo"])
            self.assertEqual([x["agents"] for x in records], [0, count, count, 0])
            self.assertEqual(report["cases"][case]["matched_completions"], 2)
            self.assertTrue(all(x["tokens"] and not x["violations"] for x in records))
            self.assertEqual(report["cases"][case]["automatic"]["verified_with_existing"],
                             2 if case == "existing-failure" else 0)
