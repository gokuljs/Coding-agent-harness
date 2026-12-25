"""Provider and sandbox events keep their owning session and screened details."""

import json
import unittest
from unittest.mock import patch

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from coding_agent.telemetry import SessionTrace


class SessionActivity(unittest.TestCase):
    def setUp(self):
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        self.exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer = provider.get_tracer("test")

    def spans(self, name):
        return [s for s in self.exporter.get_finished_spans() if s.name == name]

    def traces(self):
        return "".join(s.to_json() for s in self.exporter.get_finished_spans())

    def test_switch_outside_a_turn_updates_only_the_continued_session(self):
        with SessionTrace("owner", share_messages=True, tracer=self.tracer, requested_model="prior") as session:
            session.observe("model_switch", {"model": "next", "provider": "openai", "choice": "continue",
                                             "key": "secret-canary", "endpoint": "url-canary"})
            session.observe("model_switch", {"model": "elsewhere", "provider": "anthropic", "choice": "fresh"})
            session.start_turn("Continue here")
            session.finish_turn("completed")
        first, second = self.spans("Cipher model switch")
        self.assertEqual(first.attributes["gen_ai.conversation.id"], "owner")
        self.assertEqual(first.attributes["gen_ai.provider.name"], "openai")
        self.assertEqual(first.attributes["gen_ai.request.model"], "next")
        self.assertEqual(first.attributes["cipher.history_choice"], "continue")
        self.assertEqual(second.attributes["cipher.history_choice"], "fresh")
        self.assertNotIn("-canary", self.traces())
        self.assertEqual(self.spans("invoke_agent Cipher")[0].attributes["gen_ai.request.model"], "next")

    def test_live_sandbox_metadata_waits_for_screened_turn_before_exporting_content(self):
        with SessionTrace("owner", share_messages=True, tracer=self.tracer,
                          settings={"OPENAI_API_KEY": "original-canary"}) as session:
            session.protect_settings({"MODAL_PROXY_TOKEN": "new-canary"})
            session.start_turn("previous-canary")
            session.observe("sandbox_activity", {"label": "Runner finished", "text": "previous-canary\n"
                                                "original-canary\nnew-canary\ncommand completed"})
            self.assertNotIn("command completed", self.traces())
            self.assertNotIn("-canary", self.traces())
            session.observe("output", {"event": {"type": "message", "role": "assistant",
                                                  "text": "API key: previous-canary"}})
            session.finish_turn("completed")
            session.observe("sandbox_activity", {"label": "Sandbox terminated", "text": "new-canary"})
        live, closed = self.spans("Cipher sandbox activity")
        details, after = self.spans("Sandbox activity details")
        self.assertEqual(details.parent.span_id, live.context.span_id)
        self.assertEqual(after.parent.span_id, closed.context.span_id)
        self.assertEqual(closed.attributes["gen_ai.conversation.id"], "owner")
        self.assertIn("command completed", json.loads(details.attributes["cipher.sandbox.activity"])[0]["text"])
        self.assertIn("Sandbox terminated", after.attributes["cipher.sandbox.activity"])
        self.assertNotIn("-canary", self.traces())

    def test_disabled_content_and_screening_failure_keep_only_safe_progress(self):
        for share in (False, True):
            with SessionTrace("owner", share_messages=share, tracer=self.tracer) as session:
                with patch("coding_agent.trace_transcript.screen_transcript", side_effect=ValueError):
                    session.observe("sandbox_activity", {"label": "guest-canary", "text": "failure-canary"})
        self.assertEqual(len(self.spans("Cipher sandbox activity")), 2)
        self.assertNotIn("-canary", self.traces())
        self.assertEqual(self.spans("Sandbox activity details"), [])

    def test_skip_discards_unpublished_content_and_ignores_late_callbacks(self):
        with SessionTrace("owner", share_messages=True, tracer=self.tracer) as session:
            session.start_turn("prompt-canary")
            session.queue_prompt()
            session.observe("agent", {"id": "a", "role": "explorer", "parent_id": "", "status": "running"})
            child = session.specialist("a", "child-canary", None)
            child.observe("sandbox_activity", {"label": "Runner finished", "text": "child-files-canary"})
            session.observe("sandbox_activity", {"label": "Runner finished", "text": "files-canary"})
            session.stop()
            previous = self.traces()
            session.stop()
            child.observe("sandbox_activity", {"label": "Later", "text": "late-canary"})
            session.observe("model_switch", {"choice": "fresh", "provider": "modal", "model": "model-canary"})
            session.start_turn("next-canary")
            session.finish_turn("completed")
        self.assertEqual(self.traces(), previous)
        self.assertNotIn("-canary", previous)
        self.assertEqual(self.spans("Sandbox activity details"), [])
        self.assertEqual(self.spans("Agent transcript"), [])
