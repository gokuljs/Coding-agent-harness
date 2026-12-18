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


class SessionCase(unittest.IsolatedAsyncioTestCase):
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
            observe=lambda kind, data: self.tape.append({"sequence": len(self.tape) + 1, "kind": kind, "data": data}),
            **kwargs,
        )

    async def send(self, **message):
        await self.session.handle(message)
        if self.session._task:
            await asyncio.wait_for(self.session._task, 2)

    async def decision(self, name, approved=False, cancelled=False):
        async with asyncio.timeout(2):
            while not self.session._approval or self.session._approval[1].done():
                await asyncio.sleep(0)
        approval = next(event for event in reversed(self.events) if event["type"] == "approval_required")
        self.assertEqual(approval["name"], name)
        await self.session.handle({"type": "approval", "approval_id": approval["approval_id"],
                                   "approved": approved, "cancelled": cancelled})


class ContextSessionTests(SessionCase):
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

    async def test_memory_review_is_separate_from_sandbox_changes_and_exit_is_cancellable(self):
        patch = AsyncMock()
        self.start(review_patch=patch, sandbox_activity=lambda *args: self.fail("guest activity"))
        await self.project.memory.extract("durable", AsyncMock(return_value=MEMORIES))
        await self.session.handle({"type": "command", "name": "exit"})
        await self.decision("save_memory", cancelled=True)
        await self.session._task
        self.assertEqual(self.project.memory.pending_count, 1)
        self.assertFalse(any(e["type"] == "exit_ready" for e in self.events))
        self.assertFalse((self.root / ".cipher").exists())
        await self.session.handle({"type": "command", "name": "memory", "argument": "review"})
        await self.decision("save_memory", approved=True)
        await self.session._task
        self.assertIn("python -m unittest", self.project.index)
        self.assertEqual(self.project.memory.pending_count, 0)
        patch.assert_not_awaited()
        await self.send(type="command", name="exit")
        self.assertTrue(any(e["type"] == "exit_ready" for e in self.events))
        self.assertNotIn("python -m unittest", str(self.tape))


MEMORIES = json.dumps({"memories": [
    {"topic": "commands", "key": "Tests", "text": "Run python -m unittest"},
]})


class PrivateContextTests(SessionCase):
    async def test_topic_only_project_is_private_even_with_ordinary_read(self):
        directory = self.root / ".cipher/memory"
        directory.mkdir(parents=True)
        (directory / "facts.md").write_text("sensitive topic")
        self.start(ModelResponse([ToolCallPart("read", {"path": ".cipher/memory/facts.md"})]),
                   answer("sensitive topic"))
        await self.send(type="prompt", text="read topic")
        await self.session.close()
        self.assertNotIn("sensitive topic", str(self.tape))
        self.assertIn("sensitive topic", str(self.events))
        await replay(self.tape)

    async def test_local_skill_descriptions_are_private_before_activation(self):
        directory = self.root / ".agents/skills/example"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text("---\nname: example\ndescription: internal note\n---\nBody")
        self.start(answer("internal note"))
        await self.send(type="prompt", text="list skills")
        await self.session.close()
        self.assertNotIn("internal note", str(self.tape))
        await replay(self.tape)
