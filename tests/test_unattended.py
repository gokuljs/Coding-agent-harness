import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent.feedback.verification import Verdict
from coding_agent.microvm_policy import ISOLATION_REQUIRED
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

    async def test_chat_keeps_its_own_versions_across_turns(self):
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.base / "state")))
        self.session.restore_proposal("3" * 32)
        original = self.root / "one.md"
        original.write_text("before")
        result = await self.perform(ToolCallPart("read", {"path": "one.md"}))
        self.assertEqual(result.outcome, "completed", result.message)
        original.write_text("another chat")
        for value in ("first", "second"):
            result = await self.perform(ToolCallPart("write", {"path": "two.md", "content": value}))
            self.assertEqual(result.outcome, "completed", result.message)
            self.assertEqual((self.root / "two.md").read_text(), value)
        await self.perform(ToolCallPart("read", {"path": "one.md"}))
        self.assertIn("before", self.session._history[-2].parts[0].content)
        result = await self.perform(ToolCallPart("write", {"path": "one.md", "content": "late"}))
        self.assertEqual(result.error_type, "PublicationFailed", result.message)
        self.assertIsNotNone(self.session.proposal)
        self.assertEqual(original.read_text(), "another chat")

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

    async def test_no_applicable_check_completes_new_files_and_regular_edits(self):
        (self.root / "existing.py").write_text("before")
        result = await self.perform(
            ToolCallPart("write", {"path": "module.py", "content": "x = 1"}),
            ToolCallPart("write", {"path": "existing.py", "content": "after"}),
        )
        self.assertEqual((result.outcome, result.error_type), ("completed", None), result.message)
        self.assertEqual((result.verification, result.files_modified), ("unverified", 2))
        self.assertIn("No applicable", result.message)
        self.assertEqual((self.root / "module.py").read_text(), "x = 1")
        self.assertEqual((self.root / "existing.py").read_text(), "after")

    async def test_exhausted_repairs_preserve_the_original_workspace(self):
        with patch.object(self.session, "_repair_stop", return_value=True):
            result = await self.perform(ToolCallPart("write", {"path": "module.py", "content": "broken"}))
        self.assertEqual((result.outcome, result.verification), ("failed", "failed"))
        self.assertFalse((self.root / "module.py").exists())

    async def test_unavailable_required_check_blocks_writes(self):
        verdict = Verdict("unverified", "pytest unavailable")
        with patch.object(self.session, "_verify_completion", return_value=verdict):
            result = await self.perform(ToolCallPart("write", {"path": "module.py", "content": "agent"}))
        self.assertEqual((result.outcome, result.files_modified), ("failed", 0))
        self.assertEqual((result.error_type, result.verification), ("VerificationIncomplete", "unverified"))
        self.assertFalse((self.root / "module.py").exists())

    async def test_unverified_patch_does_not_replace_a_concurrent_edit(self):
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.base / "state")))
        self.session.restore_proposal("4" * 32)
        (self.root / "module.py").write_text("before")

        async def conflict():
            (self.root / "module.py").write_text("user edit")
            return Verdict("unverified", "No applicable check", no_applicable_check=True)

        with patch.object(self.session, "_verify_completion", conflict):
            result = await self.perform(ToolCallPart("write", {"path": "module.py", "content": "agent"}))
        self.assertEqual((result.error_type, result.files_modified), ("PublicationFailed", 0))
        self.assertIsNotNone(self.session.proposal)
        self.assertIn("+agent", self.session.proposal.preview)
        self.assertEqual((self.root / "module.py").read_text(), "user edit")

    async def test_invalid_workspace_prevents_publication(self):
        verdict = Verdict("unverified", "changed workspace", unsafe_workspace=True)
        with patch.object(self.session, "_verify_completion", return_value=verdict):
            result = await self.perform(ToolCallPart("write", {"path": "module.py", "content": "agent"}))
        self.assertEqual(result.error_type, "PublicationFailed")
        self.assertFalse((self.root / "module.py").exists())


class GuestPublication(GuestCase):
    async def prepare_guest(self, call=None, *, isolated=True):
        events = []
        session = create_session(self, self.main, events.append, activity=lambda *_: None, unattended=True)
        self.addAsyncCleanup(session.close)
        session.enable_supervision({})
        await self.main.ensure_started()
        if isolated:
            self.main._isolated = True
        self.responses = iter([
            ModelResponse([call or ToolCallPart("write", {"path": "note.md", "content": "from guest"})]),
            ModelResponse([TextPart("Done")]),
        ])
        return session, events

    async def test_read_only_answer_survives_an_unverified_guest_with_no_patch(self):
        session, events = await self.prepare_guest(ToolCallPart("read", {"path": "code"}), isolated=False)
        with patch.object(session, "_review_patch", wraps=self.main.review_patch) as review:
            result = await session.run_prompt("read code")
        review.assert_awaited_once()
        self.assertIn("original", session._history[-2].parts[0].content)
        self.assertEqual((result.outcome, result.message, result.files_modified), ("completed", "Done", 0))
        self.assertFalse(self.main.automatic_ready)
        self.assertFalse(any(e["type"] == "approval_required" for e in events))

    async def test_unverified_guest_cannot_publish_an_unexpected_patch_after_a_read(self):
        session, _ = await self.prepare_guest(ToolCallPart("read", {"path": "code"}), isolated=False)
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.host.parent / "state")))
        session.restore_proposal("6" * 32)
        (self.runner.root / "code").write_text("unexpected change")
        result = await session.run_prompt("read code")
        self.assertEqual((result.error_type, result.files_modified), ("PublicationFailed", 0))
        self.assertIn(ISOLATION_REQUIRED, result.message)
        self.assertTrue(session.proposal.blocked)
        self.assertEqual((self.host / "code").read_text(), "original")

    async def test_late_guest_review_rejects_a_replaced_upload_folder(self):
        session, events = await self.prepare_guest()
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.host.parent / "state")))
        session.restore_proposal("7" * 32)
        (self.runner.root / "new").write_text("late edit")
        self.host.rename(self.host.with_name("original"))
        self.host.mkdir()
        with patch.object(session, "_request_approval", return_value="approved") as approve:
            await session._run_patch_review()
        approve.assert_not_awaited()
        self.assertIsNone(session.proposal)
        self.assertIn("workspace directory changed", str(events))
        self.assertFalse((self.host / "new").exists())

    async def test_late_guest_review_records_changes_before_approval(self):
        session, _ = await self.prepare_guest()
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.host.parent / "state")))
        session.restore_proposal("8" * 32)
        (self.runner.root / "new").write_text("late edit")
        with patch.object(session, "_request_approval", return_value="denied"):
            await session._run_patch_review()
        self.assertIsNotNone(session.proposal)
        self.assertFalse((self.host / "new").exists())
        with patch.object(session, "_request_approval", return_value="approved"):
            await session._run_patch_review()
        self.assertIsNone(session.proposal)
        self.assertEqual((self.host / "new").read_text(), "late edit")
        self.assertIsNone(await self.main.review_patch())

    async def test_unverified_guest_cannot_write_or_auto_approve(self):
        session, events = await self.prepare_guest(isolated=False)
        self.main.isolation_error = "Rebuild the selected image and pin the new version."
        result = await session.run_prompt("write note")
        self.assertEqual((result.error_type, result.files_modified), ("TaskBlocked", 0))
        self.assertEqual(result.message, self.main.isolation_error)
        self.assertFalse(any(e["type"] == "approval_required" for e in events))
        self.assertFalse((self.runner.root / "note.md").exists())
        self.assertFalse((self.host / "note.md").exists())

    async def test_unavailable_guest_commands_block_the_run_even_if_the_model_would_claim_success(self):
        session, _ = await self.prepare_guest(ToolCallPart("bash", {"command": "pwd"}), isolated=False)
        result = await session.run_prompt("check the working directory")
        self.assertEqual((result.error_type, result.files_modified), ("TaskBlocked", 0))
        self.assertIn(ISOLATION_REQUIRED, result.message)
        self.assertFalse(self.runner.calls)

    async def test_guest_cannot_change_files_after_verification(self):
        session, _ = await self.prepare_guest(ToolCallPart("write", {"path": "code", "content": "change"}))

        async def late_change():
            write = await self.main.prepare("write", {"path": "note.md", "content": "late"})
            await write.execute()
            return await self.main.review_patch()

        with patch.object(session, "_review_patch", late_change):
            result = await session.run_prompt("write note")
        self.assertEqual((result.error_type, result.files_modified), ("PublicationFailed", 0))
        self.assertIn("changed after verification", result.message)
        self.assertFalse((self.host / "note.md").exists())
        self.assertEqual((self.host / "code").read_text(), "original")

    async def test_isolated_guest_can_publish_observed_edits_without_an_applicable_check(self):
        session, events = await self.prepare_guest(ToolCallPart("write", {"path": "code", "content": "change"}))
        result = await session.run_prompt("edit code")
        self.assertEqual((result.outcome, result.error_type), ("completed", None), result.message)
        self.assertEqual((result.verification, result.files_modified), ("unverified", 1))
        self.assertEqual((self.host / "code").read_text(), "change")
        self.assertFalse(any(e["type"] == "approval_required" for e in events))
        self.assertIsNone(await self.main.review_patch())

    async def test_missing_guest_check_preserves_host_and_proposal(self):
        session, _ = await self.prepare_guest(ToolCallPart("write", {"path": "code", "content": "change"}))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.host.parent / "state")))
        session.restore_proposal("5" * 32)
        with patch.object(session, "_verify_completion", return_value=Verdict("unverified", "pytest unavailable")):
            result = await session.run_prompt("edit code")
        self.assertEqual((result.outcome, result.error_type), ("failed", "VerificationIncomplete"), result.message)
        self.assertEqual((result.verification, result.files_modified), ("unverified", 0))
        self.assertEqual((self.host / "code").read_text(), "original")
        self.assertIsNotNone(session.proposal)
        self.assertIn("+change", session.proposal.preview)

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
