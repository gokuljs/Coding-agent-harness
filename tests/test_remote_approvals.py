import asyncio
import unittest

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.agent import AgentSession
from coding_agent.tools import PreparedTool


class Model:
    def __init__(self):
        self.steps = iter([[
            ToolCallPart("bash", {"command": "test"}),
            ToolCallPart("service", {"name": "web", "action": "start"}),
            ToolCallPart("delete", {"path": "important"}),
        ], [TextPart("done")], [TextPart("done")]])

    async def request(self, messages, tools):
        return ModelResponse(next(self.steps))


class Remote:
    definitions = []
    automatic_ready = True

    def __init__(self):
        self.cleaned = []
        self.executed = []

    async def prepare_call(self, name, args, identifier):
        async def execute():
            self.executed.append(name)
            return '{"status":"running"}'
        return PreparedTool(name, execute, auto_eligible=name != "delete")

    async def end_task(self, keep):
        self.cleaned.append(set(keep))


class GuestApprovalTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = asyncio.Queue()
        self.guest = Remote()
        self.session = AgentSession(Model(), self.guest, self.events.put_nowait, sandbox_activity=lambda *_: None)
        self.addAsyncCleanup(self.session.close)

    async def next(self):
        async with asyncio.timeout(3):
            while True:
                event = await self.events.get()
                self.assertNotEqual(event["type"], "approval_state")
                if event["type"] == "approval_required" or event.get("phase") == "idle":
                    return event

    async def test_automatic_from_start_and_only_keep_the_requested_instance(self):
        for _ in range(2):
            await self.session.handle({"type": "prompt", "text": "go"})
        review = await self.next()
        self.assertEqual(review["name"], "delete")
        self.assertFalse(review.get("allow_all"))
        self.assertEqual(self.guest.executed, ["bash", "service"])
        for name in ("web", "nonexistent"):
            await self.session.handle({"type": "keep_service", "name": name})
        await self.session.handle({"type": "approval", "approval_id": review["approval_id"], "approved": False})
        self.assertEqual((await self.next()).get("phase"), "idle")
        self.assertEqual(self.guest.cleaned, [{"web"}, set()])

    async def test_unverified_remote_never_offers_local_grant(self):
        self.guest.automatic_ready = False
        await self.session.handle({"type": "prompt", "text": "go"})
        review = await self.next()
        self.assertEqual(review["name"], "bash")
        self.assertFalse(review.get("allow_all"))
        await self.session.close()
        self.assertEqual(self.guest.executed, [])
        self.assertEqual(self.guest.cleaned, [set()])
