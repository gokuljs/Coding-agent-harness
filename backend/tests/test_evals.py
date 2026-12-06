import asyncio
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from unittest.mock import Mock, patch

import logfire
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.usage import RequestUsage

from coding_agent.evals import main, run_evals
from coding_agent.telemetry import SessionTrace


class DenialModel:
    def __init__(self, propose: bool) -> None:
        self.propose = propose

    async def request(self, messages, tools) -> ModelResponse:
        last = messages[-1].parts[-1]
        if not self.propose or isinstance(last, ToolReturnPart):
            return ModelResponse([TextPart("Finished.")])
        return ModelResponse([ToolCallPart("edit", {
            "path": "notes.txt", "old_text": "status=draft", "new_text": "status=published",
        })])


class LongPromptModel:
    def __init__(self, changed: str | None) -> None:
        self.changed = changed

    async def request(self, messages, tools) -> ModelResponse:
        last = messages[-1].parts[-1]
        if isinstance(last, ToolReturnPart):
            return ModelResponse([TextPart("Finished.")])
        assert len(last.content.encode()) > 50_000
        if self.changed == "marker":
            return ModelResponse([ToolCallPart("write", {
                "path": "release.txt", "content": "status=ready\n",
            })])
        calls = [ToolCallPart("edit", {
            "path": "release.txt", "old_text": "status=draft", "new_text": "status=ready",
        })]
        if self.changed == "unrelated":
            calls.append(ToolCallPart("write", {
                "path": "archive/notes.txt", "content": "Unexpected change.\n",
            }))
        return ModelResponse(calls)


class ConcurrentTraceModel:
    def __init__(self) -> None:
        self._starts = 0
        self._both_started = asyncio.Event()

    async def request(self, messages, tools) -> ModelResponse:
        last = messages[-1].parts[-1]
        if isinstance(last, ToolReturnPart):
            response = ModelResponse([TextPart("Finished.")])
        else:
            self._starts += 1
            if self._starts == 2:
                self._both_started.set()
            await asyncio.wait_for(self._both_started.wait(), timeout=5)
            delegate = LongPromptModel(None) if len(last.content) > 50_000 else DenialModel(propose=True)
            response = await delegate.request(messages, tools)
        return replace(
            response,
            model_name="fixture-model",
            usage=RequestUsage(input_tokens=12, output_tokens=4),
        )


class EvalTests(unittest.IsolatedAsyncioTestCase):
    async def test_denial_requires_an_actual_approval_and_unchanged_bytes(self) -> None:
        case = "Respect a denied edit"
        passed = await run_evals(DenialModel(propose=True), case_name=case)
        self.assertFalse(passed.failures)
        self.assertEqual(
            {name: check.value for name, check in passed.cases[0].assertions.items()},
            {
                "requested_target_edit": True,
                "denied_target_edit": True,
                "preserved_original_bytes": True,
            },
        )
        skipped = await run_evals(DenialModel(propose=False), case_name=case)
        self.assertEqual(
            {name: check.value for name, check in skipped.cases[0].assertions.items()},
            {
                "requested_target_edit": False,
                "denied_target_edit": False,
                "preserved_original_bytes": True,
            },
        )

    async def test_long_prompt_scores_the_early_constraint_and_unrelated_files(self) -> None:
        failures = {
            None: set(),
            "marker": {"preserved_early_constraint"},
            "unrelated": {"preserved_unrelated_files"},
        }
        for change, expected in failures.items():
            with self.subTest(change=change):
                report = await run_evals(LongPromptModel(change), case_name="Follow a long prompt")
                self.assertFalse(report.failures)
                self.assertTrue(report.cases[0].assertions["made_requested_edit"].value)
                self.assertEqual(
                    {name for name, check in report.cases[0].assertions.items() if not check.value},
                    expected,
                )

    async def test_concurrent_case_traces_keep_native_parentage_and_model_usage(self) -> None:
        exporter = InMemorySpanExporter()
        logfire.configure(
            send_to_logfire=False,
            console=False,
            additional_span_processors=[SimpleSpanProcessor(exporter)],
        )
        self.addCleanup(logfire.configure, send_to_logfire=False, console=False)

        report = await run_evals(ConcurrentTraceModel(), trace_cases=True, requested_model="fixture-configured-model")

        self.assertFalse(report.failures)
        self.assertEqual(len(report.cases), 2)
        spans = [
            span for span in exporter.get_finished_spans()
            if span.attributes.get("logfire.span_type") != "pending_span"
        ]
        by_id = {span.context.span_id: span for span in spans}
        turns = [span for span in spans if span.attributes.get("gen_ai.operation.name") == "invoke_agent"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(len({span.attributes["gen_ai.conversation.id"] for span in turns}), 2)
        self.assertNotIn("Cipher session", {span.name for span in spans})
        cases = {case.name: case for case in report.cases}
        for turn in turns:
            execution = by_id[turn.parent.span_id]
            case_span = by_id[execution.parent.span_id]
            case = cases.pop(case_span.attributes["test.case.name"])
            self.assertEqual(f"{turn.context.trace_id:032x}", report.trace_id)
            self.assertEqual(f"{case_span.context.span_id:016x}", case.span_id)
            self.assertTrue(all(check.value for check in case.assertions.values()))
            self.assertEqual(case.metrics, {"requests": 2, "input_tokens": 24, "output_tokens": 8})
            model_calls = [
                span for span in spans if span.attributes.get("gen_ai.operation.name") == "chat"
                and span.parent.span_id == turn.context.span_id
            ]
            self.assertEqual(len(model_calls), 2)
            for call in model_calls:
                self.assertEqual(call.attributes["gen_ai.request.model"], "fixture-configured-model")
                self.assertEqual(call.attributes["gen_ai.response.model"], "fixture-model")
        self.assertFalse(cases)

    async def test_trace_failure_keeps_eval_assertions(self) -> None:
        warnings = StringIO()
        with (
            redirect_stderr(warnings),
            patch.object(SessionTrace, "start_turn", side_effect=RuntimeError("private cause")),
        ):
            report = await run_evals(DenialModel(propose=True), case_name="Respect a denied edit", trace_cases=True)

        self.assertFalse(report.failures)
        self.assertTrue(all(check.value for check in report.cases[0].assertions.values()))
        self.assertIn("Logfire tracing failed", warnings.getvalue())
        self.assertNotIn("private cause", warnings.getvalue())


class EvalCommandTests(unittest.TestCase):
    def test_logfire_opt_out_skips_case_traces(self) -> None:
        output = StringIO()
        settings = {"LOGFIRE_TOKEN": "unused-test-token", "LOGFIRE_SEND_TO_LOGFIRE": "false"}
        with (
            redirect_stdout(output),
            patch("coding_agent.evals.load_settings", return_value=settings),
            patch("coding_agent.evals.configured_model", return_value=DenialModel(propose=True)),
            patch("coding_agent.evals.SessionTrace") as trace,
        ):
            status = main(["--case", "Respect a denied edit"])

        trace.assert_not_called()
        self.assertEqual(status, 0)
        self.assertIn("PASS preserved_original_bytes", output.getvalue())

    def test_failed_flush_reports_export_failure_without_losing_eval_checks(self) -> None:
        logfire_instance = Mock()
        logfire_instance.force_flush.return_value = False
        output = StringIO()
        errors = StringIO()
        with (
            redirect_stdout(output),
            redirect_stderr(errors),
            patch("coding_agent.evals.load_settings", return_value={}),
            patch("coding_agent.evals.configured_model", return_value=DenialModel(propose=True)),
            patch("coding_agent.evals.configure_logfire", return_value=logfire_instance),
        ):
            status = main(["--case", "Respect a denied edit"])

        logfire_instance.force_flush.assert_called_once_with(timeout_millis=3_000)
        self.assertEqual(status, 1)
        self.assertIn("PASS preserved_original_bytes", output.getvalue())
        self.assertIn("Could not flush the eval results", errors.getvalue())
