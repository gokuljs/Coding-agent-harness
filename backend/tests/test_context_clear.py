import asyncio
from unittest.mock import AsyncMock

from coding_agent.replay import replay
from test_context_session import SessionCase, MEMORIES, answer


class ClearTests(SessionCase):
    async def test_cancel_then_retry_extraction_and_approve_before_reset(self):
        self.start(answer("answer"), RuntimeError(), answer("bad"), answer(MEMORIES), answer("new"))
        await self.send(type="prompt", text="old prompt")
        old_history = list(self.session._history)
        await self.session.handle({"type": "command", "name": "clear"})
        await self.decision("retry_extraction", cancelled=True)
        await self.session._task
        self.assertEqual(self.session._history, old_history)
        await self.session.handle({"type": "command", "name": "clear"})
        await self.decision("retry_extraction", approved=True)
        await self.decision("save_memory", approved=True)
        await self.session._task
        self.assertTrue(any(e["type"] == "cleared" for e in self.events))
        self.assertEqual(len(self.session._history), 1)
        self.assertIn("python -m unittest", self.project.index)
        self.assertFalse(self.model.request.await_args_list[2].args[1])
        await self.send(type="prompt", text="new prompt")
        self.assertNotIn("old prompt", str(self.model.request.await_args))
        self.assertIn("python -m unittest", str(self.model.request.await_args))
        await self.session.close()
        await replay(self.tape)

    async def test_skip_still_reviews_pending_suggestions_and_failed_save_can_pause(self):
        self.start(answer("done"), answer("invalid"))
        await self.send(type="prompt", text="old prompt")
        await self.project.memory.extract("earlier", AsyncMock(return_value=MEMORIES))
        await self.session.handle({"type": "command", "name": "clear"})
        await self.decision("retry_extraction")
        async with asyncio.timeout(2):
            while not any(e.get("name") == "save_memory" for e in self.events):
                await asyncio.sleep(0)
        (self.root / ".cipher").write_text("concurrent change")
        await self.decision("save_memory", approved=True)
        await self.decision("retry_save", cancelled=True)
        await self.session._task
        self.assertEqual(self.project.memory.pending_count, 1)
        self.assertEqual(len(self.session._history), 3)
        self.assertFalse(any(e["type"] == "cleared" for e in self.events))

    async def test_replay_after_compaction_and_clear_starts_from_normal_instructions(self):
        from test_context_compaction import SUMMARY

        self.start(answer("old " * 1000), answer("[]"), answer(SUMMARY),
                   answer("after compact"), answer("[]"), answer("after clear"))
        await self.send(type="prompt", text="first")
        await self.send(type="command", name="compact")
        await self.send(type="prompt", text="second")
        await self.send(type="command", name="clear")
        await self.send(type="prompt", text="third")
        await self.session.close()
        await replay(self.tape)
