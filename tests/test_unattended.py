import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.native_sandbox import IsolationError
from coding_agent.tools import WorkspaceTools
from coding_agent.worker import create_session


class Unattended(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.base / "workspace"
        self.root.mkdir()
        self.events = []
        self.session = create_session(self, WorkspaceTools(self.root), self.events.append, unattended=True)
        self.addAsyncCleanup(self.session.close)
        self.session.enable_supervision({})
        self.calls = []

    async def request(self, messages, tools):
        self.assertIn("report_blocker", {tool.name for tool in tools})
        if self.calls:
            calls, self.calls = self.calls, []
            return ModelResponse(calls)
        return ModelResponse([TextPart("Done")])

    async def perform(self, *calls):
        self.calls = calls
        async with asyncio.timeout(10):
            result = await self.session.run_prompt("Do this.")
        self.assertFalse(any(e["type"] == "approval_required" for e in self.events))
        self.assertFalse(self.session._approve_all)
        return result

    async def test_sandboxed_edits_and_commands_need_no_prompt(self):
        result = await self.perform(
            ToolCallPart("write", {"path": "note.md", "content": "one"}),
            ToolCallPart("bash", {"command": "printf two >> note.md", "network": True}),
        )
        self.assertEqual(result.outcome, "completed", result.message)
        self.assertEqual((self.root / "note.md").read_text(), "onetwo")

    async def test_missing_information_stops_the_batch(self):
        result = await self.perform(ToolCallPart("report_blocker", {"reason": "Missing spec"}),
                                    ToolCallPart("write", {"path": "note.md", "content": "later"}))
        self.assertEqual((result.error_type, result.message), ("TaskBlocked", "Missing spec"))
        self.assertFalse((self.root / "note.md").exists())

    async def test_external_file_is_untouched(self):
        target = self.base / "outside"
        result = await self.perform(ToolCallPart("write", {"path": str(target), "content": "unsafe"}))
        self.assertEqual(result.error_type, "TaskBlocked")
        self.assertFalse(target.exists())

    async def test_no_fallback_to_host_edits_if_isolation_fails(self):
        with patch("coding_agent.native_sandbox.NativeSandbox.verify", side_effect=IsolationError("failed")):
            result = await self.perform(ToolCallPart("write", {"path": "note.md", "content": "unsafe"}))
        self.assertEqual(result.error_type, "TaskBlocked")
        self.assertFalse((self.root / "note.md").exists())

    async def test_destructive_git_is_blocked(self):
        result = await self.perform(ToolCallPart("bash", {"command": "git reset --hard"}))
        self.assertEqual(result.error_type, "TaskBlocked")
        self.assertIn("Git", result.message)
