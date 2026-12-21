"""Check the SDK's live and finished records without sending anything to Logfire."""

import json
import unittest
from unittest.mock import patch

import logfire
from logfire._internal.exporters.test import TestExporter
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from pydantic_ai.messages import ModelRequest

from coding_agent.telemetry import SessionTrace, configure_logfire


class LogfireSDKTests(unittest.TestCase):
    def setUp(self):
        self.exporter = TestExporter()
        configure = logfire.configure

        def offline(**kwargs):
            kwargs.pop("token")
            kwargs.update(local=True, send_to_logfire=False, metrics=False,
                          additional_span_processors=[SimpleSpanProcessor(self.exporter)])
            return configure(**kwargs)

        with patch.object(logfire, "configure", side_effect=offline):
            client = configure_logfire({"LOGFIRE_TOKEN": "offline"})
        self.tracer = client.config.get_tracer_provider().get_tracer("cipher")
        self.spans = self.exporter.exported_spans

    def test_live_activity_precedes_screened_text_and_long_answers_stay_readable(self):
        answer = "Fix the session cookie. " + "界" * 25000 + " End."
        with SessionTrace("sdk", tracer=self.tracer, share_messages=True) as session:
            session.queue_prompt()
            session.start_turn("Test my login")
            session.observe("model_request", {"messages": [ModelRequest.user_text_prompt("Test my login")]})
            pending = [s.name for s in self.spans if s.attributes.get("logfire.span_type") == "pending_span"]
            self.assertIn("invoke_agent Cipher", pending)
            self.assertIn("chat", pending)
            self.assertNotIn("Test my login", "".join(s.to_json() for s in self.spans))
            session.observe("model_error", {"type": "ContextOverflow"})
            session.observe("output", {"event": {"type": "message", "role": "assistant", "text": answer}})
            session.finish_turn("completed")

        final = [s for s in self.spans if s.attributes.get("logfire.span_type") == "span"]
        run, = [s for s in final if s.name == "invoke_agent Cipher"]
        self.assertIn("Fix the session cookie.", run.attributes["final_result"])
        parts = [s.attributes["cipher.transcript"] for s in final if s.name == "Cipher transcript part"]
        self.assertEqual(json.loads("".join(parts))[-1]["parts"][0]["content"], answer)

    def test_other_attributes_still_use_sdk_scrubbing(self):
        span = self.tracer.start_span("unrelated")
        span.set_attribute("final_result", "password: private-value")
        span.end()
        self.assertNotIn("private-value", self.spans[-1].to_json())
