import asyncio
import unittest
from dataclasses import dataclass

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.agent import AgentSession


class Script:
    def __init__(self, *steps):
        self.steps = iter(steps)

    async def request(self, messages, tools):
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        return ModelResponse([TextPart("done")]) if not step else ModelResponse(
            [ToolCallPart(name, {}) for name in step.split()]
        )


@dataclass
class Action:
    approval: str
    auto_eligible: bool
    completed: list

    async def execute(self):
        self.completed.append(self.approval)
        return "ok"


class Tools:
    definitions = []

    def __init__(self):
        self.completed = []

    async def prepare(self, name, arguments):
        return Action(name, name in {"write", "edit", "bash"}, self.completed)


class ApprovalTest(unittest.IsolatedAsyncioTestCase):
    def start(self, *steps):
        self.events = asyncio.Queue()
        self.tools = Tools()
        self.session = AgentSession(Script(*steps), self.tools, self.events.put_nowait)
        self.addAsyncCleanup(self.session.close)
        return self.session.handle({"type": "prompt", "text": "start"})

    async def next(self, kind="approval_required"):
        async with asyncio.timeout(3):
            while True:
                item = await self.events.get()
                if item["type"] == kind or item.get("phase") == "idle":
                    return item

    async def decide(self, request, approved=True, **options):
        await self.session.handle({"type": "approval", "approval_id": request["approval_id"],
                                   "approved": approved, **options})

    async def enable(self):
        request = await self.next()
        self.assertTrue(request.get("allow_all"), request)
        await self.decide(request, all=True)
        self.assertTrue((await self.next("approval_state"))["active"])

    async def test_grant_survives_denial_and_covers_next_queued_prompt(self):
        await self.start("write edit browser bash", "", "write", "")
        await self.session.handle({"type": "prompt", "text": "second"})
        await self.enable()
        protected = await self.next()
        self.assertEqual(protected["name"], "browser")
        self.assertFalse(protected.get("allow_all"))
        await self.decide(protected, all=True)
        self.assertEqual((await self.next("error"))["type"], "error")
        await self.decide(protected, approved=False)
        self.assertEqual((await self.next()).get("phase"), "idle")
        self.assertEqual(self.tools.completed, ["write", "edit", "bash", "write"])
        self.assertTrue(self.session._approve_all)

    async def test_steering_keeps_grant_and_revocation_restores_prompts(self):
        await self.start("edit browser", "bash browser", "write", "")
        await self.enable()
        self.assertEqual((await self.next())["name"], "browser")
        await self.session.handle({"type": "steer", "text": "continue"})
        self.assertEqual((await self.next())["name"], "browser")
        self.assertEqual(self.tools.completed, ["edit", "bash"])
        await self.session.handle({"type": "approvals_off"})
        self.assertFalse((await self.next("approval_state"))["active"])
        await self.session.handle({"type": "steer", "text": "continue"})
        self.assertEqual((await self.next())["name"], "write")

    async def test_one_shot_and_stale_decisions_do_not_grant_trust(self):
        await self.start("write bash edit", "")
        first = await self.next()
        await self.decide(first, all=True, trust=True)
        self.assertEqual((await self.next("error"))["type"], "error")
        await self.decide(first)
        second = await self.next()
        await self.decide(first, all=True)
        self.assertEqual((await self.next("error"))["type"], "error")
        await self.decide(second)
        self.assertEqual((await self.next())["name"], "edit")

    async def test_closing_after_failure_or_cancellation_clears_the_active_indicator(self):
        for step in (ValueError("model failure"), "browser"):
            await self.start("edit", step)
            await self.enable()
            if isinstance(step, str):
                await self.next()
            else:
                self.assertEqual((await self.next()).get("phase"), "idle")
            await self.session.close()
            self.assertFalse((await self.next("approval_state"))["active"])

    async def test_immediate_revocation_does_not_turn_a_grant_into_approval_once(self):
        await self.start("write edit", "")
        await self.decide(await self.next(), all=True)
        await self.session.handle({"type": "approvals_off"})
        self.assertEqual((await self.next())["name"], "edit")
        self.assertFalse(self.tools.completed)
