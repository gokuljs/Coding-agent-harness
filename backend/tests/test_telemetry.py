from __future__ import annotations

import unittest
from time import time_ns
from unittest.mock import patch

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from coding_agent.telemetry import SessionTrace, configure_logfire


class TelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.addCleanup(provider.shutdown)
        self.enterContext(patch("coding_agent.telemetry.trace.get_tracer", provider.get_tracer))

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

    @staticmethod
    def record(session: SessionTrace, steps: list[tuple[str, dict]]) -> None:
        start = time_ns()
        for index, (kind, data) in enumerate(steps, start=1):
            session.record({"sequence": index, "time_ns": start + index * 1000, "kind": kind, "data": data})
