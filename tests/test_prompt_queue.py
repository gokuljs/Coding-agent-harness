"""Deliver accepted prompts in order and discard cancelled inputs."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart

from coding_agent.agent import AgentSession
from coding_agent.context.limits import ModelLimits
from coding_agent.context.project import ProjectContext


class PromptQueueTests(IsolatedAsyncioTestCase):
    definitions = []

    def setUp(self):
        self.requests = []
        self.events = asyncio.Queue()
        self.session = AgentSession(self, self, self.events.put_nowait)
        self.addAsyncCleanup(self.session.close)

    async def request(self, messages, tools):
        self.requests.append([part.content for message in messages for part in message.parts
                              if isinstance(part, UserPromptPart)])
        return ModelResponse([TextPart("done")])

    async def prompt(self, text):
        await self.session.handle({"type": "prompt", "text": text})

    async def idle(self):
        async with asyncio.timeout(2):
            while (event := await self.events.get()).get("phase") != "idle":
                self.assertNotEqual(event["type"], "error", event)

    async def test_repeated_prompts_run_once_each_with_steering_applied_to_the_first(self):
        await self.prompt(" ")
        self.assertEqual(self.events.get_nowait()["type"], "error")
        await self.prompt("same prompt")
        await self.session.handle({"type": "steer", "text": "clarify"})
        await self.prompt("same prompt")
        await self.idle()
        self.assertEqual(self.requests, [
            ["same prompt", "clarify"],
            ["same prompt", "clarify", "same prompt"],
        ])

    async def test_cancel_before_dispatch_and_cancel_before_first_task_step(self):
        await self.prompt("cancel immediately")
        await self.session.handle({"type": "cancel_prompt"})
        await self.prompt("cancel after dispatch")
        await self.prompt("keep")
        # The drain task creates the first prompt task on this loop tick.
        await asyncio.sleep(0)
        await self.session.handle({"type": "cancel_prompt"})
        await self.idle()
        self.assertEqual(self.requests, [["keep"]])

    async def test_close_cancels_every_waiting_prompt(self):
        await self.prompt("first")
        await self.prompt("second")
        await self.session.close()
        self.assertEqual(self.requests, [])
        self.assertFalse(self.session._prompts)

    async def test_compaction_replays_waiting_inputs_without_queuing_twice(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.session._project = ProjectContext(root, ModelLimits())
        await self.session.handle({"type": "command", "name": "compact", "argument": ""})
        await self.prompt("first")
        await self.prompt("second")
        await self.idle()
        self.assertEqual(self.requests, [["first"], ["first", "second"]])
