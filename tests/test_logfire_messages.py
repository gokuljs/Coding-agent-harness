"""Exercise the run and model messages Logfire receives from a workspace."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.agent import AgentSession
from coding_agent.context.limits import ModelLimits
from coding_agent.context.project import ProjectContext
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.evaluation import _FixtureTools, _Model, _StatusCheck
from coding_agent.telemetry import SessionTrace


def messages(span, direction):
    return json.loads(span.attributes[f"gen_ai.{direction}.messages"])


class LogfireMessages(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "AGENTS.md").write_text("project-instructions")
        (self.root / "app.py").write_text("visible-file")
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        self.exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.trace = self.enterContext(SessionTrace(
            "test", tracer=provider.get_tracer("test"), share_messages=True,
        ))
        self.steps = []

    async def request(self, messages, tools):
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return ModelResponse([step])

    async def run_prompts(self, *prompts, model=None, feedback=None):
        events = asyncio.Queue()
        session = AgentSession(
            model or self, _FixtureTools(self.root), events.put_nowait, telemetry=self.trace,
            project=ProjectContext(self.root, ModelLimits()), limits=ModelLimits(), feedback=feedback,
        )
        try:
            async with asyncio.timeout(5):
                for prompt in prompts:
                    await session.handle({"type": "prompt", "text": prompt})
                while (event := await events.get()).get("phase") != "idle":
                    if event["type"] == "approval_required":
                        await session.handle({"type": "approval", "approval_id": event["approval_id"], "approved": True})
        finally:
            await session.close()
        self.assertEqual(self.steps, [])
        self.spans = self.exporter.get_finished_spans()
        self.runs = [s for s in self.spans if s.attributes.get("gen_ai.operation.name") == "invoke_agent"]
        self.chats = [s for s in self.spans if s.attributes.get("gen_ai.operation.name") == "chat"]

    async def test_messages_survive_tools_and_stay_in_their_own_turn(self):
        self.steps = [ToolCallPart("read", {"path": "app.py"}), TextPart("Found it."), TextPart("Hello!")]
        await self.run_prompts("Read the example", "Hi")
        first, last, greeting = self.chats
        details = {s.parent.span_id: s for s in self.spans if s.name == "Model messages"}
        self.assertEqual(len(details), 3)
        self.assertLessEqual(first.end_time, last.start_time)
        first, last, greeting = [details[s.context.span_id] for s in self.chats]
        self.assertIn("project-instructions", first.attributes["gen_ai.input.messages"])
        self.assertIn("project-instructions", self.runs[0].attributes["gen_ai.system_instructions"])
        self.assertEqual(messages(first, "input")[-1]["parts"][0]["content"], "Read the example")
        self.assertEqual(messages(greeting, "input")[-1]["parts"][0]["content"], "Hi")
        self.assertEqual(messages(last, "output")[0]["parts"][0]["content"], "Found it.")
        self.assertEqual(messages(greeting, "output")[0]["parts"][0]["content"], "Hello!")
        # The request includes history, but the run summary stays within the turn.
        self.assertIn("Read the example", greeting.to_json())
        self.assertNotIn("Read the example", self.runs[1].to_json())
        self.assertEqual(messages(first, "output")[0]["parts"][0]["arguments"], {"path": "app.py"})
        self.assertIn("visible-file", messages(last, "input")[-1]["parts"][0]["result"])
        read, = [s for s in self.spans if s.name == "execute_tool read"]
        detail, = [s for s in self.spans if s.name == "Tool input and result"]
        self.assertEqual(detail.parent.span_id, read.context.span_id)
        self.assertEqual(json.loads(detail.attributes["gen_ai.tool.call.arguments"]), {"path": "app.py"})
        self.assertIn("visible-file", detail.attributes["gen_ai.tool.call.result"])
        history = json.loads(self.runs[0].attributes["pydantic_ai.all_messages"])
        self.assertEqual([m["role"] for m in history], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(history[0]["parts"][0]["content"], "Read the example")
        self.assertEqual(history[-1]["parts"][0]["content"], "Found it.")
        self.assertEqual(self.runs[0].attributes["final_result"], "Found it.")
        self.assertNotIn("-canary", "".join(s.to_json() for s in self.spans))
        self.assertFalse(any(span.name == "Cipher payload" for span in self.spans))
        self.assertNotIn("[private context]", "".join(s.to_json() for s in self.spans))

    async def test_exhausted_repairs_keep_the_actual_final_answer_and_error(self):
        file = self.root / "app.py"
        file.write_text("status: int = 401\n")
        feedback = FeedbackEngine(self.root, providers=[_StatusCheck("repeated-failure", file)])
        await self.run_prompts("Fix the status", model=_Model("repeated-failure", None), feedback=feedback)
        run, = self.runs
        self.assertEqual(run.attributes["error.type"], "VerificationIncomplete")
        self.assertEqual(run.attributes["cipher.verification"], "blocked")
        self.assertEqual(len(self.chats), 4)
        self.assertEqual(messages(run, "input")[0]["parts"][0]["content"], "Fix the status")
        self.assertIn("Unverified", run.attributes["final_result"])
        self.assertEqual(messages(run, "output")[0]["parts"][0]["content"], run.attributes["final_result"])

    async def test_provider_failure_and_cancellation_keep_only_safe_prompts(self):
        self.steps = [ValueError("provider-canary"), asyncio.CancelledError(), ValueError()]
        await self.run_prompts("Explain this", "Stop early", "password:\n  input-canary")
        self.assertEqual([s.attributes["cipher.outcome"] for s in self.runs], ["failed", "interrupted", "failed"])
        self.assertEqual(messages(self.runs[0], "input")[0]["parts"][0]["content"], "Explain this")
        self.assertEqual(messages(self.runs[1], "input")[0]["parts"][0]["content"], "Stop early")
        self.assertEqual(len([s for s in self.spans if s.name == "Model messages"]), 3)
        self.assertNotIn("-canary", "".join(s.to_json() for s in self.spans))

    async def test_late_secrets_are_masked_even_on_earlier_calls(self):
        self.steps = [
            ToolCallPart("read", {"path": "app.py"}), TextPart("password: echoed-canary"), TextPart("split-canary"),
        ]
        await self.run_prompts("echoed-canary", "api_key:\n  split-canary")
        self.assertEqual(len(self.chats), 3)
        self.assertEqual(len(self.runs), 2)
        self.assertNotIn("-canary", "".join(s.to_json() for s in self.spans))

    async def test_rejected_answer_can_still_identify_a_sensitive_prompt(self):
        self.steps = [
            ToolCallPart("write", {"path": "app.py", "content": "status = 401"}),
            TextPart("password: echoed-canary"),
        ]
        await self.run_prompts("echoed-canary", feedback=FeedbackEngine(self.root))
        run, = self.runs
        self.assertEqual(run.attributes["error.type"], "VerificationIncomplete")
        self.assertFalse(any("echoed-canary" in s.to_json() for s in self.spans))

    async def test_long_answer_is_bounded_in_every_logfire_view(self):
        self.steps = [TextPart("Start" + "界" * 30000 + "End")]
        await self.run_prompts("Give a long reply")
        run, = self.runs
        for key in ("final_result", "gen_ai.output.messages", "pydantic_ai.all_messages"):
            value = run.attributes[key]
            self.assertLessEqual(len(value.encode()), 65536)
            self.assertIn("Start", value)
            self.assertIn("End", value)

        parts = [s for s in self.spans if s.name == "Cipher transcript part"
                 and s.attributes["cipher.field"] == "pydantic_ai.all_messages"]
        self.assertGreater(len(parts), 1)
        raw = "".join(s.attributes["cipher.transcript"] for s in parts)
        self.assertEqual(json.loads(raw)[-1]["parts"][0]["content"], "Start" + "界" * 30000 + "End")

    async def test_screening_failure_keeps_progress_without_any_text(self):
        self.steps = [TextPart("answer-canary")]
        with patch("coding_agent.trace_transcript.screen_transcript", side_effect=ValueError):
            await self.run_prompts("prompt-canary")
        self.assertEqual(len(self.chats), 1)
        self.assertTrue(self.runs[0].attributes["cipher.screening_failed"])
        self.assertNotIn("-canary", "".join(s.to_json() for s in self.spans))

    async def test_cancel_during_cleanup_still_finishes_the_chat_and_run(self):
        entered = asyncio.Event()

        async def end_task(keep):
            entered.set()
            await asyncio.Event().wait()

        self.steps = [TextPart("Done")]
        tools = _FixtureTools(self.root)
        tools.end_task = end_task
        session = AgentSession(self, tools, lambda event: None, telemetry=self.trace,
                               project=ProjectContext(self.root, ModelLimits()), sandbox_activity=lambda *_: None)
        async with asyncio.timeout(3):
            await session.handle({"type": "prompt", "text": "Test cleanup"})
            await entered.wait()
            await session.close()
        self.assertEqual([s.attributes["gen_ai.operation.name"] for s in self.exporter.get_finished_spans()
                          if "gen_ai.operation.name" in s.attributes], ["chat", "invoke_agent"])

    async def test_automatic_compaction_traces_auxiliary_calls_without_changing_the_answer(self):
        self.steps = [TextPart("First answer"), TextPart('{"memories":[]}'),
                      TextPart("invalid summary"), TextPart("Second answer")]
        with patch("coding_agent.agent.threshold", side_effect=[None, "compact"]):
            await self.run_prompts("First", "Second")
        self.assertEqual([s.attributes.get("cipher.context.operation") for s in self.chats],
                         [None, "memory", "summary", None])
        second = self.runs[1]
        self.assertTrue(all(s.parent.span_id == second.context.span_id for s in self.chats[1:]))
        self.assertIn("project-instructions", second.attributes["gen_ai.system_instructions"])
        self.assertEqual(second.attributes["final_result"], "Second answer")
        self.assertNotIn("invalid summary", second.attributes["pydantic_ai.all_messages"])
        self.assertTrue(any("invalid summary" in s.to_json() for s in self.spans if s.name == "Model messages"))

    async def test_opt_out_keeps_successful_and_failed_prompts_private(self):
        self.trace.share_messages = False
        self.steps = [TextPart("answer-canary"), ValueError()]
        await self.run_prompts("prompt-canary", "failure-canary")
        self.assertEqual(len(self.chats), 2)
        self.assertEqual(len(self.runs), 2)
        self.assertNotIn("-canary", "".join(s.to_json() for s in self.spans))
