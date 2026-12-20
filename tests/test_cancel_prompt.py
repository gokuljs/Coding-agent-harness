import asyncio
import unittest

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.agent import AgentSession
from coding_agent.tools import PreparedTool


class CancelPrompt(unittest.IsolatedAsyncioTestCase):
    definitions = []

    async def request(self, messages, tools):
        if messages[-1].parts[0].content == "first":
            return ModelResponse([ToolCallPart("write", {})])
        self.next_history = repr(messages)
        return ModelResponse([TextPart("second finished")])

    async def prepare(self, name, args):
        return PreparedTool("pending review", self.fail)

    async def test_cancel_during_approval_keeps_the_next_prompt_and_no_orphan_call(self):
        events = asyncio.Queue()
        session = AgentSession(self, self, events.put_nowait)
        self.addAsyncCleanup(session.close)
        for text in ("first", "second"):
            await session.handle({"type": "prompt", "text": text})
        async with asyncio.timeout(1):
            while (await events.get())["type"] != "approval_required":
                pass
            await session.handle({"type": "cancel_prompt"})
            answers = []
            while (event := await events.get()).get("phase") != "idle":
                if event.get("role") == "assistant":
                    answers.append(event["text"])
        self.assertIn("cancel", answers[0].lower())
        self.assertEqual(answers[1:], ["second finished"])
        self.assertNotIn("ToolCallPart", self.next_history)
        self.assertIsNone(session._approval)
