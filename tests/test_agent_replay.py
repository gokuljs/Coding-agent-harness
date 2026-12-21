"""Root cassettes replay delegated work without starting another specialist."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.agent import AgentSession
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.recording import Recording, load_recording
from coding_agent.replay import ReplayDivergence, replay
from coding_agent.roles import BUILTINS
from coding_agent.tools import WorkspaceTools


_TASK = "private-client-42"
_STEER = {"type": "steer", "task_id": "implementer-1", "text": "private correction"}


def delegate():
    return ToolCallPart("delegate", {"tasks": [
        {"id": _TASK, "assignment": "private assignment", "role": "implementer"},
    ]})


def write():
    return ToolCallPart("write", {"path": "result.txt", "content": "private result"})


class AgentReplayTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = directory / "workspace"
        self.root.mkdir()
        self.recording = Recording(directory / "recordings", self.fail)
        self.events = asyncio.Queue()
        self.session = AgentSession(self, WorkspaceTools(self.root), self.events.put_nowait,
                                    observe=self.recording.observe, feedback=FeedbackEngine(self.root))
        self.session.configure_verification()
        self.session.enable_supervision({}, roles={role.name: role for role in BUILTINS})
        self.steps = []

    async def request(self, messages, tools):
        return ModelResponse([self.steps.pop(0)])

    async def record(self, prompts, *, approval="approve", late=False):
        try:
            async with asyncio.timeout(10):
                for prompt in prompts:
                    await self.session.handle({"type": "prompt", "text": prompt})
                    while (event := await self.events.get()).get("phase") != "idle":
                        if event["type"] != "approval_required":
                            continue
                        if approval in {"steer", "steer-and-queue"}:
                            await self.session.handle(_STEER)
                            if approval == "steer-and-queue":
                                await self.session.handle({"type": "prompt", "text": "Work alone. Next."})
                            approval = "approve"
                        elif approval == "cancel":
                            await self.session.handle({"type": "prompt", "text": "Work alone. Next."})
                            await self.session.handle({"type": "cancel_prompt"})
                        else:
                            await self.session.handle({"type": "approval", "approval_id": event["approval_id"],
                                                       "approved": approval == "approve"})
                if late:
                    await self.session.handle(_STEER)
        finally:
            await self.session.close()
            self.recording.close()
        self.assertEqual(self.steps, [])
        _, tape = load_recording(self.recording.path)
        return tape

    async def offline(self, tape):
        with patch("coding_agent.supervisor.Supervisor.begin", side_effect=AssertionError("live supervisor")), \
                patch("coding_agent.tools.WorkspaceTools.prepare", side_effect=AssertionError("live tool")):
            await replay(tape)

    async def test_tool_list_changes_between_solo_and_automatic_turns(self):
        self.steps = [TextPart("ok"), TextPart("ok"), TextPart("ok")]
        tape = await self.record(["Work alone.", "Normal prompt", "Work solo."])
        await self.offline(tape)
        definition = next(t for event in tape if event["kind"] == "model_request"
                          for t in event["data"]["tools"] if t["name"] == "delegate")
        definition["description"] = "tampered"
        with self.assertRaises(ReplayDivergence):
            await self.offline(tape)

    async def test_child_write_approval_is_replayed_as_part_of_the_delegate_call(self):
        self.steps = [delegate(), write(), TextPart("private outcome"), TextPart("done")]
        tape = await self.record(["normal"])
        self.assertTrue((self.root / "result.txt").is_file())
        (self.root / "result.txt").unlink()
        self.assertNotIn("private outcome", json.dumps(tape))
        await self.offline(tape)
        self.assertFalse((self.root / "result.txt").exists())
        decision = next(event["data"] for event in tape if event["kind"] == "approval_decision")
        decision["decision"] = "denied"
        with self.assertRaises(ReplayDivergence):
            await self.offline(tape)

    async def test_denied_approval_and_late_steering(self):
        self.steps = [delegate(), write(), TextPart("denied"), TextPart("blocked")]
        tape = await self.record(["normal"], approval="deny", late=True)
        self.assertFalse((self.root / "result.txt").exists())
        self.assertNotIn(_TASK, json.dumps(tape))
        await self.offline(tape)

    async def test_targeted_steering_interrupts_only_the_pending_child_approval(self):
        self.steps = [delegate(), write(), write(), TextPart("done"), TextPart("combined")]
        tape = await self.record(["normal"], approval="steer")
        for marker in (_TASK, "private correction", "private result", "private assignment"):
            self.assertNotIn(marker, json.dumps(tape))
        self.assertEqual(sum(event["kind"] == "approval_decision" for event in tape), 1)
        await self.offline(tape)

    async def test_cancel_during_child_approval_preserves_queued_prompt(self):
        self.steps = [delegate(), write(), TextPart("next prompt")]
        tape = await self.record(["normal"], approval="cancel")
        self.assertFalse((self.root / "result.txt").exists())
        self.assertTrue(any(event["data"].get("history_change") == "cancel" for event in tape))
        await self.offline(tape)

    async def test_an_input_can_arrive_before_steering_finishes_interrupting_an_approval(self):
        self.steps = [delegate(), write(), write(), TextPart("done"), TextPart("combined"), TextPart("next")]
        tape = await self.record(["normal"], approval="steer-and-queue")
        await self.offline(tape)

    async def test_invalid_child_approval_is_rejected_without_reaching_execution(self):
        self.steps = [delegate(), write(), TextPart("denied"), TextPart("blocked")]
        tape = await self.record(["normal"], approval="deny")
        decision = next(e["data"]["event"] for e in tape
                        if e["data"].get("event", {}).get("type") == "approval_required")
        decision["name"] = "other"
        with self.assertRaisesRegex(ReplayDivergence, "invalid delegated approval"):
            await self.offline(tape)

    async def test_rejected_delegate_is_an_offline_tool_error(self):
        self.steps = [delegate(), TextPart("no delegation")]
        tape = await self.record(["Work alone."], late=True)
        self.assertTrue(any(event["kind"] == "tool_prepare_error" for event in tape))
        await self.offline(tape)

    async def test_corrected_tool_arguments_replay_without_printing_the_first_error(self):
        self.steps = [ToolCallPart("bash", {"network": "false", "command": "echo private"}),
                      ToolCallPart("bash", {"command": "true"}), TextPart("done")]
        tape = await self.record(["run a check"])
        self.assertFalse(any(e["kind"] == "output" and e["data"]["event"]["type"] == "error" for e in tape))
        await self.offline(tape)
