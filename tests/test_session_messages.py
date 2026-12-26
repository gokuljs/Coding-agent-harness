"""Preserve user-visible answers while keeping local recordings private."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart

from coding_agent.agent import AgentSession
from coding_agent.context.limits import ModelLimits
from coding_agent.context.project import ProjectContext


class SessionMessages(IsolatedAsyncioTestCase):
    definitions = []

    async def request(self, messages, tools):
        return ModelResponse([TextPart(next(self.responses))])

    async def test_private_prompt_and_its_answer_are_omitted_from_recording(self):
        tape = []
        session = AgentSession(self, self, self.fail_if_error, observe=lambda kind, data: tape.append((kind, data)))
        self.addAsyncCleanup(session.close)
        self.responses = iter(["answer-canary"])
        result = await session.run_prompt("api_key=credential-canary")
        self.assertEqual(result.message, "answer-canary")
        self.assertTrue(any(kind == "model_response" for kind, _ in tape))
        self.assertNotIn("-canary", str(tape))

    def fail_if_error(self, event):
        self.assertNotEqual(event["type"], "error", event)

    async def test_close_during_cleanup_keeps_the_answer_and_stops_pending_work(self):
        entered = asyncio.Event()
        stopped = asyncio.Event()

        async def end_task(keep):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.end_task = end_task
        self.responses = iter(["Done"])
        session = AgentSession(self, self, self.fail_if_error, sandbox_activity=lambda *_: None)
        async with asyncio.timeout(3):
            await session.handle({"type": "prompt", "text": "Test cleanup"})
            await entered.wait()
            await session.close()
        self.assertTrue(stopped.is_set())
        self.assertEqual(session.result.message, "Done")

    async def test_automatic_compaction_keeps_the_answer_even_if_the_summary_is_invalid(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.responses = iter(["First answer", '{"memories":[]}', "invalid summary", "Second answer"])
        limits = ModelLimits()
        session = AgentSession(self, self, self.fail_if_error, project=ProjectContext(root, limits), limits=limits)
        self.addAsyncCleanup(session.close)
        with patch("coding_agent.agent.threshold", side_effect=[None, "compact"]):
            first = await session.run_prompt("First")
            second = await session.run_prompt("Second")
        self.assertEqual((first.message, second.message), ("First answer", "Second answer"))
        self.assertNotIn("invalid summary", str(session._history))
