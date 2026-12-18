from pydantic_ai.exceptions import ModelContextWindowExceededError, ModelHTTPError
from pydantic_ai.messages import ModelResponse, ToolCallPart

from coding_agent.replay import replay
from test_context_session import SessionCase, answer


class RecoveryTests(SessionCase):
    async def test_rejection_after_approved_edit_retries_the_request_once_and_replays_offline(self):
        note = self.root / "note"
        note.write_text("before")
        self.start(
            ModelResponse([ToolCallPart("edit", {"path": "note", "old_text": "before", "new_text": "after"})]),
            ModelHTTPError(400, "test", {"error": {"code": "context_length_exceeded"}}),
            answer("done"),
        )
        await self.session.handle({"type": "prompt", "text": "edit note"})
        await self.decision("edit", approved=True)
        await self.session._task
        self.assertEqual(note.read_text(), "after")
        self.assertEqual(sum(e["type"] == "approval_required" for e in self.events), 1)
        self.assertEqual(self.model.request.await_count, 3)
        original, retry = self.model.request.await_args_list[-2:]
        self.assertEqual(original.args[0][-1], retry.args[0][-1])
        self.assertLess(len(str(retry.args[0])), len(str(original.args[0])))
        self.assertIsNone(self.session._meter.limits.input_limit)
        await self.session.close()
        await replay(self.tape)

    async def test_second_rejection_preserves_original_history(self):
        (self.root / "file").write_text("evidence " * 1000)
        error = ModelContextWindowExceededError("test", "private provider detail")
        self.start(ModelResponse([ToolCallPart("read", {"path": "file"})]), error, error)
        await self.send(type="prompt", text="read file")
        self.assertEqual(self.model.request.await_count, 3)
        self.assertIn("evidence " * 200, self.session._history[-1].parts[0].content)
        self.assertNotIn("private provider detail", str(self.events))
        self.assertIn("Kept the conversation", str(self.events))
        await self.session.close()
        await replay(self.tape)

    async def test_unrelated_errors_never_retry(self):
        for error in (TimeoutError(), ModelHTTPError(401, "test"), ModelHTTPError(429, "test"),
                      ModelHTTPError(400, "test", {"message": "invalid tool"})):
            self.model.reset_mock()
            self.start(error)
            await self.send(type="prompt", text="test")
            self.model.request.assert_awaited_once()
