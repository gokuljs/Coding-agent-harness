import asyncio
import json
import tempfile
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, ToolCallPart

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.permissions import VerificationCommand
from coding_agent.feedback.session import VerificationSession
from coding_agent.feedback.state import CheckResult
from coding_agent.recording import Recording, load_recording
from coding_agent.replay import ReplayDivergence, replay
from test_context_session import SessionCase, answer
from test_feedback_verification import Fixture, write


class FeedbackReplayTests(SessionCase):
    async def offline(self, events):
        with ExitStack() as stack:
            guards = [stack.enter_context(patch(target, side_effect=AssertionError(target))) for target in (
                "subprocess.Popen", "socket.socket.connect", "pathlib.Path.write_bytes",
                "pathlib.Path.write_text", "coding_agent.tools.WorkspaceTools.prepare",
                "coding_agent.feedback.execution.processes.ProcessManager.start",
                "coding_agent.feedback.session.VerificationSession.execute",
                "coding_agent.providers.model_request", "coding_agent.microvm.MicroVMTools.ensure_started",
            )]
            await replay(events)
            for guard in guards:
                guard.assert_not_called()

    async def steer_at_verification(self, instruction):
        async with asyncio.timeout(2):
            while not any(e["type"] == "approval_required" and e["name"] == "verification" for e in self.events):
                await asyncio.sleep(0)
        await self.send(type="steer", text=instruction)
        await self.session.close()

    async def test_steering_during_final_verification_replays_before_the_answer(self):
        class FinalCheck(Fixture):
            async def run(provider, check):
                approved = await self.session.approve_verification(
                    lambda: VerificationCommand.local(self.root, ("echo", "ok"), self.root)
                )
                return CheckResult("passed" if approved else "denied")

        engine = FeedbackEngine(self.root, providers=[FinalCheck("passed")])
        self.start(write(), answer("Premature"), answer("Reconsidered"), feedback=engine)
        await self.session.handle({"type": "prompt", "text": "edit the example"})
        await self.decision("write", approved=True)
        await self.steer_at_verification("Reconsider the change")
        self.assertNotIn("Premature", str(self.events))
        self.assertIn("Reconsider the change", str(self.model.request.await_args))
        await self.offline(self.tape)

    async def test_steering_at_baseline_approval_interrupts_the_approved_write(self):
        (self.root / "pyproject.toml").touch()
        (self.root / ".cipher").mkdir()
        (self.root / ".cipher/feedback.toml").write_text(
            '[feedback]\ndiscovery = "manual"\n[tests]\ncommand = ["echo", "private-check"]\n'
        )
        target = self.root / "app.py"
        target.write_text("original")
        engine = FeedbackEngine(self.root)
        self.start(write(), answer("Left unchanged."), feedback=engine)
        self.session.verification = VerificationSession(engine, self.session.approve_verification)
        await self.session.handle({"type": "prompt", "text": "edit the example"})
        await self.decision("write", approved=True)
        instruction = "Don't touch app.py today"
        await self.steer_at_verification(instruction)
        self.assertEqual(target.read_text(), "original")
        self.assertIn(instruction, str(self.model.request.await_args))
        self.assertEqual([e["data"]["outcome"] for e in self.tape if e["kind"] == "tool_outcome"], ["interrupted"])
        self.assertNotIn("private-check", str(self.tape))
        await self.offline(self.tape)

    async def test_replay_a_private_repair_and_command_from_a_published_tape(self):
        provider = Fixture("failed")
        engine = FeedbackEngine(self.root, providers=[provider])
        command = ModelResponse([ToolCallPart("bash", {"command": "printf verified"})])
        self.start(write(), answer("too early"), write("repaired"), command, answer("done"), feedback=engine)
        self.session.verification = VerificationSession(engine, self.session.approve_verification)
        recording = Recording(Path(self.enterContext(tempfile.TemporaryDirectory())), self.fail)
        self.session._observe = recording.observe
        await self.session.handle({"type": "prompt", "text": "fix the example"})
        await self.decision("write", approved=True)
        await self.decision("write", approved=True)
        provider.status = "passed"
        await self.decision("bash", approved=True)
        await self.session._task
        await self.session.close()
        recording.close()
        _, events = load_recording(recording.path)
        self.assertEqual([e["data"]["action"] for e in events if e["kind"] == "verification"], ["retry", "pass"])
        result = next(e["data"] for e in events if e["kind"] == "tool_executed" and "command" in e["data"])
        self.assertEqual(result["command"]["exit_code"], 0)
        (self.root / "app.py").unlink()
        await self.offline(events)
        self.assertFalse((self.root / "app.py").exists())
        for invalid in (1, False, "0"):
            result["command"]["exit_code"] = invalid
            with self.assertRaises(ReplayDivergence):
                await self.offline(events)

    async def test_replay_a_text_only_result_from_before_structured_commands(self):
        self.start(ModelResponse([ToolCallPart("bash", {"command": "printf example"})]), answer("done"))
        await self.session.handle({"type": "prompt", "text": "run the command"})
        await self.decision("bash", approved=True)
        await self.session._task
        await self.session.close()
        events = json.loads(json.dumps(self.tape))
        for event in events:
            event["data"].pop("command", None)
        await self.offline(events)
