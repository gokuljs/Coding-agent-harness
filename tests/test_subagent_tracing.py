"""Exercise nested and parallel delegation with real tools and a scripted model."""

import asyncio
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.usage import RequestUsage

from coding_agent.agent import AgentSession
from coding_agent.context.limits import ModelLimits
from coding_agent.context.project import ProjectContext
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.roles import BUILTINS
from coding_agent.telemetry import Invocation, SessionTrace
from coding_agent.tools import WorkspaceTools


def delegate(*roles):
    tasks = [{"id": role, "role": role, "assignment": role} for role in roles]
    return ToolCallPart("delegate", {"tasks": tasks})


class SubagentTracingTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        trace = self.enterContext(SessionTrace(
            "test", tracer=provider.get_tracer("test"), share_messages=True,
            invocation=Invocation("run-2", "cli", "local", True),
        ))
        self.events = asyncio.Queue()
        self.session = AgentSession(
            self, WorkspaceTools(self.root), self.events.put_nowait, telemetry=trace,
            project=ProjectContext(self.root, ModelLimits()), feedback=FeedbackEngine(self.root),
        )
        self.session.configure_verification()
        self.session.enable_supervision({}, roles={role.name: role for role in BUILTINS})
        self.addAsyncCleanup(self.session.close)

    async def request(self, messages, tools):
        prompt = next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))
        step = self.steps[prompt.splitlines()[0]].pop(0)
        usage = RequestUsage(input_tokens=11, output_tokens=3, cost=Decimal("0.001"))
        return ModelResponse([await step() if callable(step) else step], usage=usage)

    async def run_prompt(self, **steps):
        self.steps = steps
        await self.session.handle({"type": "prompt", "text": "main"})
        async with asyncio.timeout(5):
            while (event := await self.events.get()).get("phase") != "idle":
                self.assertNotIn(event["type"], {"error", "approval_required"}, event)
        self.assertFalse(any(steps.values()), steps)
        self.spans = {s.context.span_id: s for s in self.exporter.get_finished_spans()}
        return "".join(s.to_json() for s in self.spans.values())

    def parent(self, span):
        parent = self.spans[span.parent.span_id]
        self.assertEqual(parent.context.trace_id, span.context.trace_id)
        return parent

    def agent(self, name):
        matches = [s for s in self.spans.values() if s.name == name]
        self.assertEqual(len(matches), 1, name)
        span = matches[0]
        self.assertEqual(span.attributes.get("gen_ai.operation.name"), "invoke_agent", name)
        return span

    def owner(self, span):
        while span.attributes.get("gen_ai.operation.name") != "invoke_agent":
            span = self.parent(span)
        return span

    async def test_nested_agents_own_their_chats_tools_and_full_screened_transcript(self):
        (self.root / "note.txt").write_text("visible-file-content\npassword: secret-canary")
        # Only the first 4,000 characters of the explorer's report reach its parent.
        report = "x" * 4050 + "complete-explorer-report"
        live = []

        async def final_answer():
            live.extend(self.exporter.get_finished_spans())
            return TextPart("final-answer")

        exported = await self.run_prompt(
            main=[delegate("implementer"), final_answer],
            implementer=[delegate("explorer"), TextPart("implementation-report")],
            explorer=[ToolCallPart("read", {"path": "note.txt"}), TextPart(report)],
        )
        main = self.agent("invoke_agent Cipher")
        for span in self.spans.values():
            self.assertEqual(span.attributes["gen_ai.conversation.id"], "test", span.name)
            self.assertEqual(span.attributes["cipher.run_id"], "run-2", span.name)
            self.assertEqual(span.attributes["cipher.source"], "cli", span.name)
            self.assertEqual(span.attributes["cipher.execution"], "local", span.name)
            self.assertTrue(span.attributes["cipher.resumed"], span.name)
        implementer = self.agent("Cipher agent 1 · implementer")
        explorer = self.agent("Cipher agent 2 · explorer")
        for child, caller in [(implementer, main), (explorer, implementer)]:
            tool = self.parent(child)
            self.assertEqual(tool.name, "execute_tool delegate")
            self.assertIs(self.owner(tool), caller)
        read, = [s for s in self.spans.values() if s.name == "execute_tool read"]
        self.assertIs(self.owner(read), explorer)
        self.assertIn(read, live)
        self.assertNotIn("visible-file-content", "".join(s.to_json() for s in live))
        chats = [s for s in self.spans.values() if s.attributes.get("gen_ai.operation.name") == "chat"]
        self.assertCountEqual([self.owner(s).name for s in chats], [main.name, implementer.name, explorer.name] * 2)
        self.assertEqual(main.attributes["gen_ai.aggregated_usage.input_tokens"], 6 * 11)
        self.assertEqual(main.attributes["gen_ai.aggregated_usage.output_tokens"], 6 * 3)
        charged = [s for s in self.spans.values() if "operation.cost" in s.attributes]
        self.assertEqual(charged, chats)
        self.assertAlmostEqual(sum(s.attributes["operation.cost"] for s in charged), 0.006)
        for text in ("note.txt", "visible-file-content", "complete-explorer-report",
                     "implementation-report", "final-answer"):
            self.assertIn(text, exported)
        self.assertNotIn("secret-canary", exported)
        self.assertNotIn("[private context]", exported)

    async def test_parallel_calls_and_retries_stay_with_the_right_sibling(self):
        both = asyncio.Barrier(2)

        async def transient():
            await both.wait()
            raise ConnectionRefusedError("provider-canary")

        async def read():
            await both.wait()
            return ToolCallPart("read", {"path": "other.txt"})

        (self.root / "other.txt").write_text("other-result")
        exported = await self.run_prompt(
            main=[delegate("explorer", "researcher"), TextPart("done")],
            explorer=[transient, TextPart("recovered")],
            researcher=[read, TextPart("found it")],
        )
        explorer = self.agent("Cipher agent 1 · explorer")
        researcher = self.agent("Cipher agent 2 · researcher")
        self.assertIs(self.parent(explorer), self.parent(researcher))
        self.assertEqual(explorer.attributes["cipher.agent.retries"], 1)
        self.assertEqual(researcher.attributes["cipher.agent.retries"], 0)
        read_span, = [s for s in self.spans.values() if s.name == "execute_tool read"]
        self.assertIs(self.owner(read_span), researcher)
        self.assertIn("recovered", exported)
        self.assertIn("other-result", exported)
        self.assertNotIn("provider-canary", exported)
