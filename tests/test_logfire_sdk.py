"""Check the SDK's live and finished records without sending anything to Logfire."""

import json
import unittest
from unittest.mock import patch

import logfire
from logfire._internal.exporters.test import TestExporter
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart

from coding_agent.recording import serialize_model_response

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

    def test_live_tool_ids_link_to_messages_without_exposing_provider_values(self):
        raw_id = "provider-controlled-id"
        with SessionTrace("sdk", tracer=self.tracer, share_messages=True,
                          requested_model="custom?api_key=model-canary") as session:
            session.start_turn("Go")
            session.observe("model_request", {"messages": [ModelRequest.user_text_prompt("Go")]})
            response = ModelResponse([ToolCallPart("read", {"path": "example"}, raw_id)])
            session.observe("model_response", {"response": serialize_model_response(response)})
            session.observe("tool_execute", {"name": "read"}, tool_call_id=raw_id)
            session.observe("tool_executed", {"result": "ok"}, tool_call_id=raw_id)
            session.observe("tool_outcome", {"name": "read", "content": "ok"}, tool_call_id=raw_id)
            session.finish_turn("completed")
        raw = "".join(s.to_json() for s in self.spans)
        self.assertNotIn("model-canary", raw)
        self.assertNotIn(raw_id, raw)
        ids = {s.attributes["gen_ai.tool.call.id"] for s in self.spans if s.name == "execute_tool read"}
        history = json.loads(self.spans[-1].attributes["pydantic_ai.all_messages"])
        self.assertEqual(len(ids), 1)
        for message in history[1:]:
            self.assertIn(message["parts"][0]["id"], ids)

    def test_other_attributes_still_use_sdk_scrubbing(self):
        span = self.tracer.start_span("unrelated")
        span.set_attribute("final_result", "password: private-value")
        span.end()
        self.assertNotIn("private-value", self.spans[-1].to_json())


class CaptureSettings(unittest.TestCase):
    def test_missing_token_and_explicit_opt_out_skip_configuration(self):
        with patch.object(logfire, "configure") as configure:
            for settings in ({}, {"LOGFIRE_TOKEN": " "},
                             {"LOGFIRE_TOKEN": "offline", "LOGFIRE_SEND_TO_LOGFIRE": "false"}):
                self.assertIsNone(configure_logfire(settings))
            configure.assert_not_called()

    def test_worker_captures_content_with_a_token_alone(self):
        from coding_agent.worker import _open_session_trace

        settings = {"LOGFIRE_TOKEN": "offline"}
        with patch.object(logfire, "configure") as configure:
            self.assertIs(configure_logfire(settings), configure.return_value)
        self.assertEqual(configure.call_args.kwargs["service_name"], "cipher")
        self.assertFalse(configure.call_args.kwargs["console"])
        with _open_session_trace("test", settings) as session:
            self.assertTrue(session.share_messages)

    def test_eval_capture_keeps_the_enclosing_case(self):
        from coding_agent.evals import _case_trace

        from opentelemetry.sdk.trace import TracerProvider

        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        exporter = TestExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("eval")
        with patch("coding_agent.telemetry.trace.get_tracer", return_value=tracer):
            with tracer.start_as_current_span("case") as case, _case_trace(None) as session:
                session.start_turn("eval prompt")
                session.finish_turn("completed")
        run, = [s for s in exporter.exported_spans if s.name == "invoke_agent Cipher"]
        self.assertIn("eval prompt", run.attributes["gen_ai.input.messages"])
        self.assertEqual(run.parent.span_id, case.get_span_context().span_id)

    def test_failed_tracer_allows_worker_to_continue(self):
        from coding_agent import worker

        with patch.object(worker, "SessionTrace", side_effect=RuntimeError("secret-canary")), \
                patch.object(worker, "_emit") as emit:
            with worker._open_session_trace("session", {}) as session:
                self.assertIsNone(session)
            self.assertNotIn("secret-canary", str(emit.call_args))
