"""Verification spans open as checks start, including checks on the same revision."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from coding_agent.agent import AgentSession
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.state import Check, CheckResult, Run
from coding_agent.telemetry import SessionTrace
from coding_agent.tools import WorkspaceTools


class CheckStarts(SpanProcessor):
    def __init__(self):
        self.started = []

    def on_start(self, span, parent_context=None):
        if span.name == "Cipher verification check":
            self.started.append((span.context.span_id, dict(span.attributes)))


class LiveChecks(IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.starts = CheckStarts()
        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        provider.add_span_processor(self.starts)
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.trace = self.enterContext(SessionTrace("test", tracer=provider.get_tracer("test")))
        self.feedback = FeedbackEngine(root)
        self.progress = []
        self.feedback.on_result = lambda run, result: self.progress.append(result.status)
        session = AgentSession(self, WorkspaceTools(root), self.fail, feedback=self.feedback, telemetry=self.trace)
        self.addAsyncCleanup(session.close)
        self.check = Check("tests:private-path", "private-command", frozenset())
        self.trace.start_turn("test")

    def finished(self):
        return [s for s in self.exporter.get_finished_spans() if s.name == "Cipher verification check"]

    async def test_matching_checks_finish_independently_and_only_export_safe_fields(self):
        first = Run("private-workspace", "local", self.check, 2)
        second = Run("private-workspace", "local", self.check, 2)
        for run in (first, second):
            self.feedback.on_result(run, CheckResult("running"))
        self.assertEqual(len(self.starts.started), 2)
        self.assertFalse(self.finished())
        for _, attributes in self.starts.started:
            self.assertEqual(attributes["cipher.check.name"], "tests")
            self.assertEqual(attributes["cipher.check.status"], "running")
            self.assertNotIn("private-", str(attributes))
        self.feedback.on_result(second, CheckResult("failed", summary="private-failure", duration_ms=13))
        self.feedback.on_result(first, CheckResult("passed", duration_ms=24))
        failed, passed = self.finished()
        self.assertEqual(failed.context.span_id, self.starts.started[1][0])
        self.assertEqual(passed.context.span_id, self.starts.started[0][0])
        self.assertEqual(failed.status.status_code, StatusCode.ERROR)
        self.assertEqual(passed.attributes["cipher.check.duration_ms"], 24)
        self.assertEqual(passed.attributes["cipher.check.status"], "passed")
        self.assertNotIn("private-", failed.to_json() + passed.to_json())
        self.assertEqual(self.progress, ["running", "running", "failed", "passed"])

    async def test_skipped_start_and_interrupted_run_both_finish(self):
        run = Run("workspace", "local", self.check, 1)
        self.feedback.on_result(run, CheckResult("denied"))
        self.feedback.on_result(run, CheckResult("running"))
        self.trace.finish_turn("interrupted")
        denied, interrupted = self.finished()
        self.assertEqual(denied.attributes["cipher.check.status"], "denied")
        self.assertEqual(interrupted.attributes["cipher.check.status"], "interrupted")
        self.assertEqual(interrupted.parent.span_id, denied.parent.span_id)
