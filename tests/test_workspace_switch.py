import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic_ai.messages import ModelResponse, TextPart

from coding_agent.agent import AgentSession
from coding_agent.context.limits import ModelLimits
from coding_agent.context.project import ProjectContext
from coding_agent.feedback.permissions import VerificationCommand
from coding_agent.memory.extraction import Suggestion
from coding_agent.tools import WorkspaceTools


class WorkspaceSwitch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = ProjectContext(self.root, ModelLimits())
        self.events = asyncio.Queue()
        self.recorded = []
        self.session = AgentSession(
            self, WorkspaceTools(self.root), self.events.put_nowait, project=self.project,
            observe=lambda kind, data: self.recorded.append(kind),
        )
        self.addAsyncCleanup(self.session.close)

    async def request(self, messages, tools):
        return ModelResponse([TextPart("finished")])

    async def check_switch(self):
        await self.session.handle({"type": "prepare_workspace_switch"})
        return self.events.get_nowait()

    async def test_idle_check_does_not_record_or_close_the_session(self):
        self.assertEqual(await self.check_switch(), {"type": "workspace_switch_ready"})
        self.assertEqual(self.recorded, [])
        self.assertEqual(await self.check_switch(), {"type": "workspace_switch_ready"})

    async def test_prompt_blocks_switch_from_dispatch_until_idle(self):
        await self.session.handle({"type": "prompt", "text": "continue"})
        self.assertEqual((await self.check_switch())["type"], "workspace_switch_blocked")
        answers = []
        async with asyncio.timeout(3):
            while (event := await self.events.get()).get("phase") != "idle":
                if event.get("role") == "assistant":
                    answers.append(event["text"])
        self.assertEqual(answers, ["finished"])
        self.assertEqual(await self.check_switch(), {"type": "workspace_switch_ready"})

    async def test_command_blocks_switch_before_its_first_status_event(self):
        await self.session.handle({"type": "command", "name": "skills"})
        self.assertEqual((await self.check_switch())["type"], "workspace_switch_blocked")

    async def test_pending_memory_stays_available_for_review(self):
        self.project.memory.propose(Suggestion("commands", "tests", "Run tests with bun test."))
        result = await self.check_switch()
        self.assertEqual(result["type"], "workspace_switch_blocked")
        self.assertIn("/memory", result["message"])
        self.assertEqual(self.project.memory.pending_count, 1)
        self.assertEqual(self.recorded, [])

    async def test_switch_does_not_interrupt_a_verification_approval(self):
        command = VerificationCommand.local(self.root, ("echo", "check"), self.root)
        async with asyncio.timeout(3):
            decision = asyncio.create_task(self.session.approve_verification(lambda: command))
            while (event := await self.events.get())["type"] != "approval_required":
                pass
            self.assertEqual((await self.check_switch())["type"], "workspace_switch_blocked")
            await self.session.handle({"type": "approval", "approval_id": event["approval_id"], "approved": True})
            self.assertTrue(await decision)
