"""Approval recordings can be replayed without a project or trust store."""

import asyncio
import json
import unittest
from dataclasses import dataclass

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.agent import AgentSession
from coding_agent.context.privacy import private_event
from coding_agent.replay import ReplayDivergence, replay


class Script:
    def __init__(self, names):
        self.names = names

    async def request(self, messages, tools):
        names, self.names = self.names, []
        if names:
            return ModelResponse([ToolCallPart(name, {}) for name in names])
        return ModelResponse([TextPart("Done.")])


@dataclass
class Action:
    approval: str | None
    auto_eligible: bool

    async def execute(self):
        return "tool result"


class Tools:
    definitions = []

    async def prepare(self, name, arguments):
        return Action(None if name == "read" else name, name == "edit")


class WithVerification(AgentSession):
    async def _before_tool(self, name, arguments):
        if name == "read":
            self._verification_prompt = True
            try:
                await self._request_approval("verification", "private check", tool_call_id="check", allow_all=True)
            finally:
                self._verification_prompt = False
        return None, None


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    async def record(self, names):
        events = []
        output = asyncio.Queue()

        def observe(kind, data):
            events.append({"kind": kind, "sequence": len(events) + 1, "data": data})

        session = WithVerification(Script(names), Tools(), output.put_nowait, observe=observe)
        first = True
        try:
            async with asyncio.timeout(3):
                await session.handle({"type": "prompt", "text": "Run checks."})
                while (event := await output.get()).get("phase") != "idle":
                    if event["type"] != "approval_required":
                        continue
                    if event["name"] == "protected":
                        await session.handle({"type": "approvals_off"})
                    await session.handle({
                        "type": "approval", "approval_id": event["approval_id"], "approved": True,
                        **({"all": True} if first and event.get("allow_all") else {}),
                    })
                    first = False
        finally:
            await session.close()
        return events

    async def test_replays_grant_and_revocation_across_protected_actions(self):
        tape = await self.record(["edit", "edit", "protected", "edit"])
        self.assertIn({"type": "approvals_off"}, [e["data"]["message"] for e in tape if e["kind"] == "input"])
        await replay(tape)
        for event in tape:
            if event["kind"] != "session_close":
                event["data"] = private_event(event["kind"], event["data"])
        await replay(tape)

    async def test_approval_inside_a_private_check_can_skip_later_tool_prompts(self):
        tape = await self.record(["read", "edit"])
        self.assertNotIn("private check", json.dumps(tape))
        await replay(tape)

    async def test_ordinary_approvals_replay_without_new_fields(self):
        await replay(await self.record(["protected"]))

    async def test_rejects_automatic_flag_without_eligibility(self):
        tape = await self.record(["protected"])
        next(e["data"] for e in tape if e["kind"] == "tool_prepared")["automatic"] = True
        with self.assertRaises(ReplayDivergence):
            await replay(tape)
