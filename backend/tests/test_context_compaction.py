from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from coding_agent.context.compaction import trim_results
from coding_agent.replay import replay
from test_context_session import SessionCase, answer


class TrimTests(SessionCase):
    async def test_manual_trim_preserves_pairs_errors_and_latest_results(self):
        self.start(answer("done"))
        self.session._history.append(ModelRequest.user_text_prompt("review"))
        for name, content, outcome in [
            ("bash", "x" * 5000, "success"), ("bash", "error" * 500, "failed"),
            ("read", "same" * 1000, "success"), ("read", "same" * 1000, "success"),
            ("grep", "latest" * 400, "success"),
        ]:
            call = ToolCallPart(name, {})
            self.session._history.extend([
                ModelResponse([call]), ModelRequest([ToolReturnPart(name, content, call.tool_call_id, outcome=outcome)])
            ])
        old = list(self.session._history)
        await self.send(type="command", name="microcompact")
        new = self.session._history
        self.assertLess(len(new[3].parts[0].content), 1500)
        self.assertIn("Identical", new[7].parts[0].content)
        self.assertIs(new[5], old[5])
        self.assertEqual(old[-4:], new[-4:])
        self.assertEqual(new, trim_results(new))
        for index in range(2, len(new), 2):
            self.assertEqual(new[index].parts[0].tool_call_id, new[index + 1].parts[0].tool_call_id)
        self.model.request.assert_not_awaited()
        self.assertEqual(self.project.memory.pending_count, 0)
        await self.send(type="prompt", text="continue")
        await self.session.close()
        await replay(self.tape)
