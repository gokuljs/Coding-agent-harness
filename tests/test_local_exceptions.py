"""One-action exceptions cannot expand permissions for following calls."""

import shlex
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart

from coding_agent.agent import AgentSession
from coding_agent.local_actions import LocalActions
from coding_agent.replay import replay
from coding_agent.tools import WorkspaceToolError, WorkspaceTools, workspace_tool_definitions


class LocalExceptions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        self.tools = WorkspaceTools(self.root)
        self.reviewed = []

        async def decline(preview):
            self.reviewed.append(preview)
            return False

        self.actions = LocalActions(self.tools, decline)
        self.addAsyncCleanup(self.actions.end_task)

    async def test_only_local_commands_can_request_the_network_explicitly(self):
        def bash_fields(definitions):
            return next(t for t in definitions if t.name == "bash").parameters_json_schema["properties"]

        self.assertIn("network", bash_fields(self.tools.definitions))
        self.assertNotIn("network", bash_fields(workspace_tool_definitions()))
        for value in ("true", 1, None, []):
            with self.subTest(value=value), self.assertRaises(WorkspaceToolError):
                await self.actions.prepare("bash", {"command": "true", "network": value})

    async def test_network_request_is_ineligible_and_expires_after_one_command(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            code = f"import socket; socket.create_connection({listener.getsockname()!r}, timeout=1).close()"
            command = shlex.join([sys._base_executable, "-IS", "-c", code])
            request = await self.actions.prepare("bash", {"command": command, "network": True})
            self.assertFalse(request.auto_eligible)
            self.assertIn("network", request.approval.lower())
            self.assertEqual((await request.execute()).exit_code, 0)
            with self.assertRaises(WorkspaceToolError):
                await request.execute()
            ordinary = await self.actions.prepare("bash", {"command": command})
            self.assertTrue(ordinary.auto_eligible)
            self.assertNotEqual((await ordinary.execute()).exit_code, 0)

    async def test_approved_network_does_not_authorize_deletions(self):
        (self.root / "keep").write_text("private work")
        request = await self.actions.prepare("bash", {"command": "rm keep", "network": True})
        with self.assertRaises(WorkspaceToolError):
            await request.execute()
        self.assertEqual((self.root / "keep").read_text(), "private work")
        self.assertIn("keep", self.reviewed[0])

    async def test_revoked_during_copy_blocks_command_and_publication(self):
        def revoked():
            raise WorkspaceToolError("Permission expired")

        command = await self.actions.prepare("bash", {"command": "echo changed > file"}, guard=revoked)
        with patch.object(self.actions.sandbox, "launch") as launch:
            with self.assertRaisesRegex(WorkspaceToolError, "expired"):
                await command.execute()
            launch.assert_not_called()
        write = await self.actions.prepare("write", {"path": "file", "content": "changed"}, guard=revoked)
        with self.assertRaisesRegex(WorkspaceToolError, "expired"):
            await write.execute()
        self.assertFalse((self.root / "file").exists())

    async def test_replay_recognizes_old_and_current_workspace_schemas(self):
        class Done:
            async def request(self, messages, tools):
                return ModelResponse([TextPart("Done.")])

        for local in (False, True):
            events = []

            def record(kind, data):
                events.append({"sequence": len(events) + 1, "kind": kind, "data": data})

            class Schema:
                definitions = workspace_tool_definitions(local=local)

            session = AgentSession(Done(), Schema(), lambda _: None, observe=record)
            await session.handle({"type": "prompt", "text": "Test"})
            await session._task
            await session.close()
            await replay(events)
