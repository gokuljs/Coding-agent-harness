import unittest

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from coding_agent.context.privacy import PRIVATE
from coding_agent.telemetry import SessionTrace


class AgentTraceTests(unittest.TestCase):
    def setUp(self):
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        self.exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.trace = self.enterContext(SessionTrace(
            "session", tracer=provider.get_tracer("test"),
        ))
        self.trace.start_turn(PRIVATE)

    def spans(self, name):
        return [span for span in self.exporter.get_finished_spans() if span.name == name]

    def report(self, task, status, *, role="implementer", parent="", reason="", **metrics):
        self.trace.observe("agent", {
            "type": "agent", "id": task, "parent_id": parent, "role": role, "status": status,
            "depth": 2 if parent else 1, "reason": reason, "prompt_id": "hidden-prompt",
            "assignment": "hidden-assignment", "detail": "hidden-detail",
            "files": ["hidden-path"], "checks": ["hidden-command"], **metrics,
        })

    def test_parallel_assignments_have_independent_intervals_and_anonymous_parent_links(self):
        self.trace.observe("tool_action", {"name": "delegate", "arguments": {}})
        self.report("hidden-write", "queued", reason="slots")
        self.report("hidden-audit", "queued", reason="dependencies", role="hidden-role")
        self.report("hidden-write", "running")
        self.report("hidden-write", "running", tokens=20)
        self.report("hidden-write", "waiting", reason="children")
        self.report("hidden-read", "queued", parent="hidden-write", role="explorer", reason="slots")
        self.report("hidden-read", "running", parent="hidden-write", role="explorer")
        self.report("hidden-read", "completed", parent="hidden-write", role="explorer")
        self.report("hidden-write", "queued", reason="resume")
        self.report("hidden-write", "running")
        self.report("hidden-write", "queued", reason="retry", retries=1)
        self.report("hidden-write", "running", retries=1)
        self.report("hidden-write", "failed", reason="denied", retries=1, repairs=2,
                    elapsed_ms=800, tokens=30, cost=0.02)
        self.report("hidden-audit", "blocked", reason="dependency_failed", role="hidden-role")
        self.trace.observe("tool_outcome", {"name": "delegate", "outcome": "completed", "content": PRIVATE})
        self.trace.finish_turn("completed")

        root, = self.spans("invoke_agent Cipher")
        write, = self.spans("Cipher agent 1 · implementer")
        audit, = self.spans("Cipher agent 2 · custom")
        read, = self.spans("Cipher agent 3 · explorer")
        self.assertEqual(write.parent.span_id, root.context.span_id)
        self.assertEqual(audit.parent.span_id, root.context.span_id)
        self.assertEqual(read.parent.span_id, write.context.span_id)
        self.assertEqual(read.attributes["cipher.agent.parent"], 1)
        self.assertEqual(read.attributes["cipher.agent.index"], 3)
        self.assertEqual(read.attributes["cipher.outcome"], "completed")
        self.assertEqual(audit.attributes["cipher.outcome"], "blocked")
        self.assertEqual(write.status.status_code, StatusCode.ERROR)
        for key, value in {"tokens": 30, "cost": 0.02, "elapsed_ms": 800, "retries": 1, "repairs": 2}.items():
            self.assertEqual(write.attributes[f"cipher.agent.{key}"], value)
        events = [s for s in self.exporter.get_finished_spans() if s.parent and s.parent.span_id == write.context.span_id
                  and "cipher.agent.status" in s.attributes]
        self.assertEqual([s.attributes["cipher.agent.status"] for s in events],
                         ["queued", "running", "waiting", "queued", "running", "queued", "running", "failed"])
        self.assertEqual([s.attributes["cipher.agent.reason"] for s in events if "cipher.agent.reason" in s.attributes],
                         ["slots", "children", "resume", "retry", "denied"])
        self.assertTrue(all(a.end_time == b.start_time for a, b in zip(events, events[1:])))
        self.assertEqual(self.spans("Cipher tool action")[0].attributes["cipher.outcome"], "completed")
        self.assertNotIn("hidden-", "".join(span.to_json() for span in self.exporter.get_finished_spans()))

    def test_turn_interruption_closes_every_agent_and_resets_indexes(self):
        self.report("hidden-first", "running")
        self.report("hidden-second", "queued", reason="slots", role="reviewer")
        self.trace.finish_turn("interrupted")
        self.trace.start_turn(PRIVATE)
        self.report("hidden-next", "cancelled", role="explorer")
        self.trace.finish_turn("interrupted")
        for name in ["1 · implementer", "2 · reviewer"]:
            interrupted, = self.spans(f"Cipher agent {name}")
            self.assertEqual(interrupted.attributes["cipher.outcome"], "interrupted")
        cancelled, = self.spans("Cipher agent 1 · explorer")
        self.assertEqual(cancelled.attributes["cipher.outcome"], "cancelled")

    def test_command_execution_spans_report_exit_status_and_timeouts(self):
        for code, timed_out, failed in [(0, False, False), (1, False, True), (-9, False, True),
                                        (0, True, True), (None, True, True)]:
            with self.subTest(exit_code=code, timed_out=timed_out):
                self.trace.observe("tool_execute", {"name": "bash"})
                self.trace.observe("tool_executed", {"result": "hidden-output", "command": {
                    "exit_code": code, "timed_out": timed_out, "duration_ms": 15, "truncated": False,
                }})
                span = self.spans("execute_tool bash")[-1]
                self.assertEqual(span.status.status_code == StatusCode.ERROR, failed)
                self.assertEqual(span.attributes["cipher.outcome"], "failed" if failed else "completed")
                self.assertEqual(span.attributes.get("cipher.command.exit_code"), code)
                self.assertEqual(span.attributes["cipher.command.timed_out"], timed_out)
                self.assertEqual(span.attributes["cipher.command.duration_ms"], 15)
                self.assertNotIn("hidden-output", span.to_json())

    def test_verdict_and_session_usage_distinguish_unknown_costs_from_zero(self):
        self.trace.observe("usage", {"tokens": 301, "elapsed_ms": 30, "model_cost": 0.12,
                                     "infrastructure_cost": None, "prompt_id": "hidden"})
        self.trace.observe("verdict", {"status": "retry", "repairs": 1})
        self.trace.observe("usage", {"tokens": 401, "elapsed_ms": 60, "model_cost": 0.14,
                                     "infrastructure_cost": 0.0})
        self.trace.observe("verdict", {"status": "pass", "repairs": 1})
        self.trace.finish_turn("completed")
        first, last = self.spans("Cipher session usage")
        self.assertNotIn("cipher.session.infrastructure_cost", first.attributes)
        self.assertEqual(last.attributes["cipher.session.infrastructure_cost"], 0)
        self.assertEqual(last.attributes["cipher.session.model_cost"], 0.14)
        self.assertEqual(last.attributes["cipher.session.tokens"], 401)
        self.assertNotIn("operation.cost", last.attributes)
        self.assertLess(self.spans("Cipher verification · retry")[0].attributes["cipher.sequence"],
                        self.spans("Cipher verification · pass")[0].attributes["cipher.sequence"])
        turn, = self.spans("invoke_agent Cipher")
        self.assertEqual(turn.attributes["cipher.verification"], "pass")
        self.assertEqual(turn.attributes["cipher.repairs"], 1)

    def test_untrusted_labels_and_steering_never_reach_payloads(self):
        self.report("hidden-id", "running", role="hidden-role", reason="hidden-label", cost="hidden-cost")
        self.trace.observe("input", {"message": {"type": "steer", "task_id": "hidden-id", "text": "hidden-text"}})
        self.trace.observe("usage", {"elapsed_ms": "hidden-elapsed", "model_cost": "hidden-cost"})
        self.trace.observe("verdict", {"status": "hidden-verdict", "repairs": "hidden-count"})
        self.report("hidden-id", "hidden-status")
        self.trace.observe("verdict", {"status": "unverified", "repairs": 3})
        self.trace.finish_turn("failed")
        steering, = self.spans("Cipher steering received")
        self.assertEqual(steering.attributes["cipher.agent.index"], 1)
        verdict, = self.spans("Cipher verification · unverified")
        self.assertEqual(verdict.status.status_code, StatusCode.ERROR)
        self.assertNotIn("hidden-", "".join(span.to_json() for span in self.exporter.get_finished_spans()))

    def test_merge_failures_after_a_completed_assignment_use_the_same_anonymous_index(self):
        self.report("hidden-id", "running")
        self.report("hidden-id", "completed")
        self.report("hidden-id", "failed", reason="conflict")
        self.trace.finish_turn("failed")
        assignment, = self.spans("Cipher agent 1 · implementer")
        failed, = self.spans("Cipher integration result")
        self.assertEqual(failed.attributes["cipher.agent.index"], assignment.attributes["cipher.agent.index"])
        self.assertEqual(failed.attributes["cipher.agent.reason"], "conflict")
        self.assertNotIn("gen_ai.operation.name", failed.attributes)
        self.assertEqual(failed.status.status_code, StatusCode.ERROR)
        turn, = self.spans("invoke_agent Cipher")
        self.assertEqual(turn.attributes["cipher.agent.count"], 1)
