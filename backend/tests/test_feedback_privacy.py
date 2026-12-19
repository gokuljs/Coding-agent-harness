import json
from unittest.mock import Mock

from pydantic_ai.messages import ModelResponse, ToolCallPart

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.replay import replay
from coding_agent.trace_payloads import payload_chunks
from test_context_session import SessionCase, answer


class FeedbackPrivacyTests(SessionCase):
    async def test_credentials_are_private_before_a_diff_or_error_can_echo_them(self):
        canary = "distinct-credential-canary"
        trace = Mock()
        write = ToolCallPart("write", {"path": "settings.py", "content": f'password="{canary}"'})
        self.start(ModelResponse([write]), answer("cancelled"), telemetry=trace,
                   feedback=FeedbackEngine(self.root))
        await self.session.handle({"type": "prompt", "text": "show the proposed edit"})
        await self.decision("write", approved=False)
        await self.session._task
        await self.session.close()
        self.assertIn(canary, str(self.events))  # The user can inspect the preview.
        self.assertNotIn(canary, json.dumps(self.tape))
        self.assertNotIn(canary, str(trace.mock_calls))
        await replay(self.tape)

    async def test_runtime_errors_and_log_arguments_stay_out_of_tapes_and_traces(self):
        canary = "private-service-log-canary"
        trace = Mock()
        bad = ToolCallPart("service", {"action": "status", "name": "missing", "extra": canary})
        self.start(ModelResponse([bad]), answer(canary), telemetry=trace, feedback=FeedbackEngine(self.root))
        await self.send(type="prompt", text="check the service")
        await self.session.close()
        self.assertTrue(any(e["kind"] == "tool_prepare_error" for e in self.tape))
        self.assertNotIn(canary, json.dumps(self.tape))
        self.assertNotIn(canary, str(trace.mock_calls))
        self.assertNotIn(canary, "".join(part for event in self.tape for part in payload_chunks(event)))
        await replay(self.tape)
