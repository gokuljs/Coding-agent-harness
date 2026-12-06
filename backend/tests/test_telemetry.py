from __future__ import annotations

import json
import unittest
from time import time_ns
from unittest.mock import patch

from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RequestUsage

from coding_agent.recording import serialize_model_request, serialize_model_response
from coding_agent.telemetry import SessionTrace, configure_logfire
from coding_agent.trace_payloads import payload_chunks


class TelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.addCleanup(provider.shutdown)
        self.enterContext(patch("coding_agent.telemetry.trace.get_tracer", provider.get_tracer))
        self.eval_tracer = provider.get_tracer("pydantic-evals")

    def test_metadata_trace_contains_the_denied_action_and_model_call_timings(self) -> None:
        steps = [
            ("input", {"message": {"type": "prompt", "text": "Edit private.md"}}),
            ("model_request", {"messages": ["Edit private.md"]}),
            ("model_response", {"response": {}}),
            ("tool_action", {"name": "edit"}),
            ("tool_prepare", {"name": "edit"}),
            ("tool_prepared", {"approval": "Replace private content?"}),
            ("output", {"event": {"type": "approval_required", "details": "Private diff"}}),
            ("input", {"message": {"type": "approval", "approved": False}}),
            ("approval_decision", {"name": "edit", "decision": "denied"}),
            ("tool_outcome", {"name": "edit", "outcome": "denied"}),
            ("output", {"event": {"type": "message", "role": "assistant", "text": "Denied"}}),
            ("session_close", {}),
        ]
        with SessionTrace("a-test-run") as session:
            self.record(session, steps)

        spans = {span.name: span for span in self.exporter.get_finished_spans()}
        root = spans["Cipher session"]
        self.assertEqual(root.attributes["cipher.end_sequence"], len(steps))
        self.assertTrue(all(span.attributes["cipher.run_id"] == "a-test-run" for span in spans.values()))
        self.assertTrue(all(span.context.trace_id == root.context.trace_id for span in spans.values()))
        self.assertEqual(spans["Cipher approval response received"].attributes["cipher.approved"], False)
        self.assertEqual(spans["Cipher approval decision"].attributes["cipher.outcome"], "denied")
        self.assertEqual(spans["Cipher tool action"].attributes["cipher.outcome"], "denied")
        self.assertNotIn("Cipher tool execution", spans)
        self.assertEqual(spans["Cipher model call"].end_time - spans["Cipher model call"].start_time, 1000)
        self.assertNotIn("private", str([span.attributes for span in spans.values()]))

    def test_open_steps_close_as_interrupted(self) -> None:
        with SessionTrace("interrupted") as session:
            self.record(session, [("tool_action", {"name": "edit"}), ("session_close", {})])

        spans = self.exporter.get_finished_spans()
        self.assertEqual({span.name for span in spans}, {"Cipher tool action", "Cipher session"})
        self.assertTrue(all(span.attributes["cipher.outcome"] == "interrupted" for span in spans))

    def test_no_configuration_without_token_or_when_disabled(self) -> None:
        self.assertIsNone(configure_logfire({}))
        self.assertIsNone(configure_logfire({"LOGFIRE_TOKEN": "unusable", "LOGFIRE_SEND_TO_LOGFIRE": "false"}))

    def test_native_turns_group_model_usage_and_distinguish_denied_and_executed_tools(self) -> None:
        token = "sk-abcdefghijklmnop1234567890"
        tool = ToolDefinition(name="edit", description="Edit a file", parameters_json_schema={"type": "object"})
        with SessionTrace("conversation", payload_chunks=payload_chunks, requested_model="configured") as session:
            session.start_turn("Edit note.txt")
            self.model_step(session, "Edit note.txt", ModelResponse([ToolCallPart("edit", {}, "deny-id")]), [tool])
            session.observe("tool_action", {"name": "edit", "arguments": {}}, tool_call_id="deny-id")
            session.observe("approval_decision", {"name": "edit", "decision": "denied"}, tool_call_id="deny-id")
            session.observe("tool_outcome", {
                "name": "edit", "outcome": "denied", "content": "The user denied this action.",
            }, tool_call_id="deny-id")
            self.model_step(session, "Edit note.txt", ModelResponse(
                [TextPart("No change")], model_name="returned", provider_name="openai",
                usage=RequestUsage(input_tokens=12, output_tokens=3),
            ), [tool])
            session.observe("output", {"event": {"type": "message", "role": "assistant", "text": "No change"}})
            session.finish_turn("completed")

            session.start_turn("Read note.txt")
            session.observe("tool_action", {"name": "read", "arguments": {"path": "note.txt"}}, tool_call_id="run-id")
            session.observe("tool_execute", {"name": "read"}, tool_call_id="run-id")
            session.observe("tool_executed", {"result": f"API_KEY={token}"}, tool_call_id="run-id")
            session.observe("tool_outcome", {
                "name": "read", "outcome": "success", "content": f"API_KEY={token}",
            }, tool_call_id="run-id")
            session.finish_turn("completed")

        spans = self.exporter.get_finished_spans()
        roots = [span for span in spans if span.attributes.get("gen_ai.operation.name") == "invoke_agent"]
        self.assertEqual(len(roots), 2)
        first, second = roots
        envelope = next(span for span in spans if span.name == "Cipher session")
        for root in roots:
            self.assertEqual(root.attributes["gen_ai.agent.name"], "Cipher")
            self.assertEqual(root.attributes["gen_ai.conversation.id"], "conversation")
            self.assertNotIn("gen_ai.usage.input_tokens", root.attributes)
            self.assertIsNone(root.parent)
            self.assertEqual([link.context for link in root.links], [envelope.context])
        self.assertNotEqual(first.context.trace_id, second.context.trace_id)
        self.assertNotEqual(first.attributes["gen_ai.agent.call.id"], second.attributes["gen_ai.agent.call.id"])
        self.assertEqual(json.loads(first.attributes["gen_ai.tool.definitions"])[0]["name"], "edit")
        history = json.loads(first.attributes["gen_ai.input.messages"])
        self.assertEqual(history[0]["parts"][0]["content"], "Edit note.txt")
        self.assertEqual(history[-1], {"role": "tool", "parts": [{
            "type": "tool_call_response", "id": "deny-id", "name": "edit", "result": "The user denied this action.",
        }]})
        self.assertEqual(json.loads(first.attributes["gen_ai.output.messages"])[0]["parts"][0]["content"], "No change")

        calls = [span for span in spans if span.attributes.get("gen_ai.operation.name") == "chat"]
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(span.parent.span_id == first.context.span_id for span in calls))
        self.assertTrue(all(span.kind == SpanKind.CLIENT for span in calls))
        self.assertEqual(calls[-1].attributes["gen_ai.request.model"], "configured")
        self.assertEqual(calls[-1].attributes["gen_ai.response.model"], "returned")
        self.assertEqual(calls[-1].attributes["gen_ai.usage.input_tokens"], 12)
        self.assertEqual(calls[-1].attributes["gen_ai.usage.output_tokens"], 3)

        approvals = [span for span in spans if span.name == "Cipher approval decision"]
        self.assertEqual(approvals[0].attributes["cipher.tool.call_id"], "deny-id")
        self.assertEqual(approvals[0].attributes["cipher.outcome"], "denied")
        executed = [span for span in spans if span.attributes.get("gen_ai.operation.name") == "execute_tool"]
        self.assertEqual(len(executed), 1)
        tool_span = executed[0]
        self.assertEqual(tool_span.parent.span_id, second.context.span_id)
        self.assertEqual(tool_span.attributes["gen_ai.tool.call.id"], "run-id")
        self.assertEqual(json.loads(tool_span.attributes["gen_ai.tool.call.arguments"]), {"path": "note.txt"})
        self.assertEqual(json.loads(tool_span.attributes["gen_ai.tool.call.result"]), "API_KEY=[redacted]")
        self.assertNotIn(token, str([span.attributes for span in spans]))

    def test_eval_turn_parents_to_active_case_and_reports_failure(self) -> None:
        with self.eval_tracer.start_as_current_span("execute case") as case:
            with SessionTrace("case-run", session_envelope=False) as session:
                session.start_turn("Read note.txt")
                session.observe("model_request", serialize_model_request([], []))
                session.observe("model_error", {"type": "ProviderError"})
                session.finish_turn("failed", "ProviderError")

        spans = {span.name: span for span in self.exporter.get_finished_spans()}
        turn = spans["invoke_agent Cipher"]
        self.assertNotIn("Cipher session", spans)
        self.assertEqual(turn.parent.span_id, case.get_span_context().span_id)
        self.assertEqual(turn.status.status_code, StatusCode.ERROR)
        self.assertEqual(turn.attributes["error.type"], "ProviderError")
        self.assertNotIn("gen_ai.output.messages", turn.attributes)
        self.assertEqual(spans["chat"].status.status_code, StatusCode.ERROR)

    @staticmethod
    def model_step(
        session: SessionTrace, prompt: str, response: ModelResponse, tools: list[ToolDefinition],
    ) -> None:
        request = ModelRequest(parts=[UserPromptPart(prompt)])
        session.observe("model_request", serialize_model_request([request], tools))
        session.observe("model_response", {"response": serialize_model_response(response)})

    @staticmethod
    def record(session: SessionTrace, steps: list[tuple[str, dict]]) -> None:
        start = time_ns()
        for index, (kind, data) in enumerate(steps, start=1):
            session.record({"sequence": index, "time_ns": start + index * 1000, "kind": kind, "data": data})
