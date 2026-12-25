import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.feedback.verification import Verdict
from coding_agent.native_sandbox import IsolationError
from coding_agent.spending import BudgetExceeded
from coding_agent.tools import WorkspaceTools
from coding_agent.worker import create_session

if __package__:
    from .test_microvm_agents import GuestCase
else:
    from test_microvm_agents import GuestCase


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
        self.assertEqual(result.verification, "not_required")
        self.assertEqual(result.files_modified, 1)
        self.assertEqual((self.root / "note.md").read_text(), "onetwo")

    async def test_missing_information_stops_the_batch(self):
        result = await self.perform(ToolCallPart("report_blocker", {"reason": "Missing spec"}),
                                    ToolCallPart("write", {"path": "note.md", "content": "later"}))
        self.assertEqual((result.error_type, result.message), ("TaskBlocked", "Missing spec"))
        self.assertFalse((self.root / "note.md").exists())

    async def test_budget_stop_preserves_the_tool_exchange_for_resume(self):
        with patch.object(self.session._local, "prepare", side_effect=BudgetExceeded("No budget")) as prepare:
            result = await self.perform(
                ToolCallPart("read", {"path": "first"}, tool_call_id="one"),
                ToolCallPart("read", {"path": "second"}, tool_call_id="two"),
            )
        self.assertEqual(result.error_type, "BudgetExceeded")
        prepare.assert_awaited_once()
        returns = self.session._history[-1].parts
        self.assertEqual([(part.tool_call_id, part.outcome) for part in returns],
                         [("one", "interrupted"), ("two", "interrupted")])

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

    async def test_unavailable_verification_still_applies_changes(self):
        result = await self.perform(ToolCallPart("write", {"path": "module.py", "content": "x = 1"}))
        self.assertEqual((result.error_type, result.verification), ("VerificationIncomplete", "unverified"))
        self.assertEqual((self.root / "module.py").read_text(), "x = 1")
        self.assertEqual(result.files_modified, 1)

    async def test_exhausted_repairs_leave_changes_in_workspace(self):
        with patch.object(self.session, "_repair_stop", return_value=True):
            result = await self.perform(ToolCallPart("write", {"path": "module.py", "content": "broken"}))
        self.assertEqual((result.outcome, result.verification), ("failed", "failed"))
        self.assertEqual((self.root / "module.py").read_text(), "broken")

    async def test_unverified_patch_does_not_replace_a_concurrent_edit(self):
        async def conflict():
            (self.root / "module.py").write_text("user edit")
            return Verdict("unverified", "missing pytest")

        with patch.object(self.session, "_verify_completion", conflict):
            result = await self.perform(ToolCallPart("write", {"path": "module.py", "content": "agent"}))
        self.assertEqual((result.error_type, result.files_modified), ("PublicationFailed", 0))
        self.assertEqual((self.root / "module.py").read_text(), "user edit")

    async def test_invalid_workspace_prevents_publication(self):
        verdict = Verdict("unverified", "changed workspace", unsafe_workspace=True)
        with patch.object(self.session, "_verify_completion", return_value=verdict):
            result = await self.perform(ToolCallPart("write", {"path": "module.py", "content": "agent"}))
        self.assertEqual(result.error_type, "PublicationFailed")
        self.assertFalse((self.root / "module.py").exists())


class GuestPublication(GuestCase):
    async def prepare_guest(self):
        events = []
        session = create_session(self, self.main, events.append, activity=lambda *_: None, unattended=True)
        self.addAsyncCleanup(session.close)
        session.enable_supervision({})
        await self.main.ensure_started()
        self.main._trusted_image = self.main._isolated = True
        self.responses = iter([
            ModelResponse([ToolCallPart("write", {"path": "note.md", "content": "from guest"})]),
            ModelResponse([TextPart("Done")]),
        ])
        return session, events

    async def test_guest_cannot_change_files_after_verification(self):
        session, _ = await self.prepare_guest()

        async def late_change():
            write = await self.main.prepare("write", {"path": "note.md", "content": "late"})
            await write.execute()
            return await self.main.review_patch()

        with patch.object(session, "_review_patch", late_change):
            result = await session.run_prompt("write note")
        self.assertEqual((result.error_type, result.files_modified), ("PublicationFailed", 0))
        self.assertIn("changed after verification", result.message)
        self.assertFalse((self.host / "note.md").exists())

    async def test_verified_guest_publishes_before_shutdown(self):
        session, events = await self.prepare_guest()
        async with asyncio.timeout(10):
            result = await session.run_prompt("write note")
        self.assertEqual((result.outcome, result.files_modified), ("completed", 1), result.message)
        self.assertEqual((self.host / "note.md").read_text(), "from guest")
        self.assertFalse(any(e["type"] == "approval_required" for e in events))
        self.assertIsNone(await self.main.review_patch())

    async def test_unconfirmed_cleanup_fails_after_publication(self):
        session, _ = await self.prepare_guest()
        with patch.object(self.main, "end_task", side_effect=RuntimeError("secret")):
            result = await session.run_prompt("write note")
        self.assertEqual((result.outcome, result.files_modified), ("failed", 1))
        self.assertIn("cleanup", result.message)
        self.assertNotIn("secret", result.message)

    async def request(self, messages, tools):
        return next(self.responses)
