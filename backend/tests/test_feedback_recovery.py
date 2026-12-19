from pydantic_ai.exceptions import ModelContextWindowExceededError
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.state import Check, CheckResult
from test_context_compaction import SUMMARY
from test_context_session import SessionCase, answer


class FeedbackRecoveryTests(SessionCase):
    def prepare_session(self, *responses):
        engine = FeedbackEngine(self.root)
        self.start(*responses, feedback=engine)
        engine.repair_attempts = 2
        state = engine.state
        lint = Check("lint", "ruff", frozenset({"example.py"}))
        state.finish(state.begin(lint), CheckResult("passed", summary="obsolete evidence"))
        state.change({"example.py"})
        tests = Check("tests", "pytest", frozenset())
        state.finish(state.begin(tests), CheckResult("failed", summary="current failure"))
        self.session._history.append(ModelRequest.user_text_prompt("fix the tests"))
        for i in range(3):
            call = ToolCallPart("read", {"path": "example.py"})
            result = ToolReturnPart("read", str(i) * 4000, call.tool_call_id)
            self.session._history.extend([ModelResponse([call]), ModelRequest([result])])

    def assert_report(self, messages):
        reports = [p.content for m in messages for p in m.parts
                   if isinstance(p, ToolReturnPart) and "Automated verification" in p.content]
        self.assertEqual(len(reports), 1)
        for detail in ("lint stale", "tests failed", "2 of 3", "current failure"):
            self.assertIn(detail, reports[0])
        self.assertNotIn("obsolete evidence", reports[0])
        self.assertNotIn("current failure", str(self.session._history))

    async def test_trim_and_overflow_rebuild_current_evidence(self):
        self.prepare_session(ModelContextWindowExceededError("test", "too large"), answer("retry"))
        self.assertTrue(self.session._trim())
        await self.session._request_model()
        self.assertEqual(self.model.request.await_count, 2)
        for request in self.model.request.await_args_list:
            self.assert_report(request.args[0])

    async def test_compaction_can_drop_every_tool_pair_without_losing_the_report(self):
        self.prepare_session(answer("[]"), answer(SUMMARY))
        self.session._history.append(ModelRequest.user_text_prompt("continue"))
        self.assertTrue(await self.session._compact())
        self.assertNotIn("ToolReturnPart", str(self.session._history))
        messages = self.session._prepare().messages
        self.assert_report(messages)
        self.assertEqual(messages[-2].parts[0].tool_call_id, messages[-1].parts[0].tool_call_id)
        self.assertEqual(self.session.feedback.repair_attempts, 2)
