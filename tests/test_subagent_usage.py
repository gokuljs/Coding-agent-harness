"""Exercise nested and parallel delegation with real tools and a scripted model."""

import asyncio
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.usage import RequestUsage

from coding_agent.agent import AgentSession
from coding_agent.context.limits import ModelLimits
from coding_agent.context.project import ProjectContext
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.roles import BUILTINS
from coding_agent.tools import WorkspaceTools


def delegate(*roles):
    tasks = [{"id": role, "role": role, "assignment": role} for role in roles]
    return ToolCallPart("delegate", {"tasks": tasks})


class SubagentUsageTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.events = asyncio.Queue()
        self.session = AgentSession(
            self, WorkspaceTools(self.root), self.events.put_nowait,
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
        events = []
        await self.session.handle({"type": "prompt", "text": "main"})
        async with asyncio.timeout(5):
            while (event := await self.events.get()).get("phase") != "idle":
                events.append(event)
                self.assertNotIn(event["type"], {"error", "approval_required"}, event)
        self.assertFalse(any(steps.values()), steps)
        return events

    async def test_nested_agents_count_each_call_once_and_keep_file_contents_private(self):
        (self.root / "note.txt").write_text("password: secret-canary")
        events = await self.run_prompt(
            main=[delegate("implementer"), TextPart("final-answer")],
            implementer=[delegate("explorer"), TextPart("implementation-report")],
            explorer=[ToolCallPart("read", {"path": "note.txt"}), TextPart("read the file")],
        )
        usage = [e for e in events if e["type"] == "usage"][-1]
        self.assertEqual(usage["input_tokens"], 6 * 11)
        self.assertEqual(usage["output_tokens"], 6 * 3)
        self.assertAlmostEqual(usage["model_cost"], 0.006)
        self.assertNotIn("secret-canary", str(events))

    async def test_parallel_calls_and_retries_stay_with_the_right_sibling(self):
        both = asyncio.Barrier(2)

        async def transient():
            await both.wait()
            raise ConnectionRefusedError("provider-canary")

        async def read():
            await both.wait()
            return ToolCallPart("read", {"path": "other.txt"})

        (self.root / "other.txt").write_text("other-result")
        events = await self.run_prompt(
            main=[delegate("explorer", "researcher"), TextPart("done")],
            explorer=[transient, TextPart("recovered")],
            researcher=[read, TextPart("found it")],
        )
        completed = {e["role"]: e for e in events if e["type"] == "agent" and e["status"] == "completed"}
        self.assertEqual(completed["explorer"]["retries"], 1)
        self.assertEqual(completed["researcher"]["retries"], 0)
        self.assertEqual(completed["explorer"]["tokens"], 14)
        self.assertEqual(completed["researcher"]["tokens"], 28)
        self.assertNotIn("provider-canary", str(events))
