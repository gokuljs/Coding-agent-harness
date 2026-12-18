import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.agent import AgentSession
from coding_agent.context.limits import ModelLimits
from coding_agent.context.project import ProjectContext
from coding_agent.replay import replay
from coding_agent.tools import WorkspaceTools


def answer(text):
    return ModelResponse([TextPart(text)])


class ContextSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.events = []
        self.tape = []
        self.model = AsyncMock()
        self.limits = ModelLimits("test")

    def start(self, *responses, **kwargs):
        self.project = ProjectContext(self.root, self.limits)
        self.model.request.side_effect = responses
        self.session = AgentSession(
            self.model, WorkspaceTools(self.root), self.events.append,
            limits=self.limits, project=self.project,
            observe=lambda kind, data: self.tape.append({"kind": kind, "data": data}),
            **kwargs,
        )

    async def send(self, **message):
        await self.session.handle(message)
        if self.session._task:
            await asyncio.wait_for(self.session._task, 2)

    async def test_commands_and_index_are_scoped_to_selected_project(self):
        (self.root / "AGENTS.md").write_text("parent rule")
        self.root /= "child"
        self.root.mkdir()
        self.start(answer("ok"))
        await self.send(type="command", name="memory")
        await self.send(type="command", name="context")
        self.model.request.assert_not_awaited()
        self.assertFalse((self.root / ".cipher").exists())
        await self.send(type="prompt", text="help")
        self.assertNotIn("parent rule", str(self.model.request.await_args))
        await self.session.close()
        await replay(self.tape)

    async def test_memory_tool_is_private_and_does_not_touch_the_sandbox(self):
        (self.root / "AGENTS.md").write_text("project rule")
        memory = self.root / ".cipher/memory"
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("See commands.md " + "x" * 1000 + " tail")
        (memory / "commands.md").write_text("private topic")
        self.start(ModelResponse([ToolCallPart("read_memory", {"name": "commands"})]),
                   answer("private topic"), sandbox_activity=lambda *args: self.fail("sandbox called"))
        await self.send(type="prompt", text="what commands?")
        first, second = self.model.request.await_args_list
        sections = first.args[0][0].parts
        self.assertIn("project rule", sections[1].content)
        self.assertIn("See commands", sections[2].content)
        self.assertNotIn("tail", sections[2].content)
        self.assertEqual(second.args[0][-1].parts[0].content, "private topic")
        self.assertIn("private topic", str(self.events))
        await self.session.close()
        self.assertNotIn("private topic", json.dumps(self.tape))
        self.assertNotIn("project rule", json.dumps(self.tape))
        await replay(self.tape)

    async def test_manual_activation_and_automatic_tool_share_the_registry(self):
        self.start(ModelResponse([ToolCallPart("activate_skill", {"name": "code-review"})]), answer("done"))
        await self.send(type="command", name="skills")
        self.assertIn("code-review [bundled]", str(self.events))
        await self.send(type="command", name="skills", argument="verification-before-completion")
        self.model.request.assert_not_awaited()
        await self.send(type="prompt", text="Use $systematic-debugging for this bug.")
        first, second = self.model.request.await_args_list
        first_text = first.args[0][0].parts[-1].content
        self.assertIn("Skill verification-before-completion", first_text)
        self.assertIn("Skill systematic-debugging", first_text)
        self.assertNotIn("Skill code-review", first_text)
        self.assertIn("Skill code-review", second.args[0][0].parts[-1].content)
        self.assertIn("lookup_skills", [tool.name for tool in second.args[1]])
        await self.session.close()
        await replay(self.tape)
