"""Trace accepted prompts exactly once, even before the agent task runs."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock

from pydantic_ai.messages import ModelResponse, TextPart

from coding_agent.agent import AgentSession
from coding_agent.context.limits import ModelLimits
from coding_agent.context.project import ProjectContext


class PromptQueueTests(IsolatedAsyncioTestCase):
    definitions = []

    def setUp(self):
        self.trace = Mock(share_messages=False)
        self.events = asyncio.Queue()
        self.session = AgentSession(self, self, self.events.put_nowait, telemetry=self.trace)
        self.addAsyncCleanup(self.session.close)

    async def request(self, messages, tools):
        return ModelResponse([TextPart("done")])

    async def prompt(self, text):
        await self.session.handle({"type": "prompt", "text": text})

    async def idle(self):
        async with asyncio.timeout(2):
            while (await self.events.get()).get("phase") != "idle":
                pass

    def lifecycle(self):
        return [name for name, _, _ in self.trace.mock_calls
                if name in {"queue_prompt", "cancel_queued", "start_turn", "finish_turn"}]

    async def test_only_accepted_prompts_create_traces(self):
        await self.prompt(" ")
        await self.prompt("same prompt")
        await self.session.handle({"type": "steer", "text": "clarify"})
        await self.prompt("same prompt")
        self.assertEqual(self.lifecycle(), ["queue_prompt", "queue_prompt"])
        await self.idle()
        self.assertEqual(self.lifecycle()[2:], ["start_turn", "finish_turn"] * 2)

    async def test_cancel_before_dispatch_and_cancel_before_first_task_step(self):
        await self.prompt("cancel immediately")
        await self.session.handle({"type": "cancel_prompt"})
        await self.prompt("cancel after dispatch")
        await self.prompt("keep")
        # The drain task creates the first prompt task on this loop tick.
        await asyncio.sleep(0)
        await self.session.handle({"type": "cancel_prompt"})
        await self.idle()
        self.assertEqual(self.lifecycle(), [
            "queue_prompt", "cancel_queued", "queue_prompt", "queue_prompt", "cancel_queued",
            "start_turn", "finish_turn",
        ])
        self.trace.start_turn.assert_called_once_with("keep")

    async def test_close_cancels_every_waiting_prompt(self):
        await self.prompt("first")
        await self.prompt("second")
        await self.session.close()
        self.assertEqual(self.lifecycle(), ["queue_prompt", "queue_prompt", "cancel_queued", "cancel_queued"])

    async def test_compaction_replays_waiting_inputs_without_queuing_twice(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.session._project = ProjectContext(root, ModelLimits())
        await self.session.handle({"type": "command", "name": "compact", "argument": ""})
        await self.prompt("first")
        await self.prompt("second")
        self.assertEqual(self.lifecycle(), ["queue_prompt", "queue_prompt"])
        await self.idle()
        self.assertEqual(self.lifecycle()[2:], ["start_turn", "finish_turn"] * 2)


class QueueSpanTests(IsolatedAsyncioTestCase):
    async def test_queued_prompts_have_separate_roots_even_when_cancelled(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from coding_agent.telemetry import SessionTrace

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        with SessionTrace("session", tracer=provider.get_tracer("test")) as trace:
            trace.queue_prompt()
            trace.start_turn("first")
            trace.queue_prompt()
            trace.finish_turn("completed")
            trace.start_turn("second")
            trace.finish_turn("completed")
            trace.queue_prompt()
            trace.cancel_queued()
        spans = exporter.get_finished_spans()
        first, second, cancelled = [s for s in spans if s.name == "invoke_agent Cipher"]
        self.assertLess(second.start_time, first.end_time)
        self.assertEqual(cancelled.attributes["cipher.outcome"], "cancelled")
        self.assertEqual(len({s.context.trace_id for s in spans}), 3)
        for root in (first, second, cancelled):
            self.assertIsNone(root.parent)
            self.assertEqual(root.attributes["gen_ai.conversation.id"], "session")
            queue, = [s for s in spans if s.parent and s.parent.span_id == root.context.span_id]
            self.assertEqual(queue.name, "Cipher prompt queue")
            self.assertLessEqual(root.start_time, queue.start_time)
            self.assertLessEqual(queue.end_time, root.end_time)
