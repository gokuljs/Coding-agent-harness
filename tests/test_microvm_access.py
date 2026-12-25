"""A project owner controls every workspace upload, across worker processes."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from coding_agent.microvm import MicroVMTools, RemoteError


class Uploads(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        self.project = self.home / "project"
        self.project.mkdir()
        (self.project / "data").write_text("project")
        self.calls = []

    def guest(self, workspace=None, version="1"):
        aws = Mock()
        aws.run_microvm.return_value = {"microvmId": "guest", "endpoint": "guest.on.aws"}
        aws.create_microvm_auth_token.return_value = {"authToken": {"X-aws-proxy-auth": "token"}}

        def request(endpoint, token, control, path, body):
            self.calls.append((path, body))
            return {"ready": True, "isolation_verified": True}

        tools = MicroVMTools(workspace or self.project, "region", "arn:aws:lambda:region:image", version,
                             aws=aws, request=request)
        tools.original_workspace = self.project
        self.addAsyncCleanup(tools.close)
        return tools

    async def test_no_unattended_upload_or_collection_without_a_grant(self):
        guest = self.guest()
        with patch("coding_agent.microvm_workspace.collect_workspace") as collect, self.assertRaisesRegex(
            RemoteError, "/sandbox"
        ):
            await guest.ensure_started()
        collect.assert_not_called()
        guest._aws.run_microvm.assert_not_called()

    async def pending_guest(self):
        guest = self.guest()
        asked, answer = asyncio.Event(), asyncio.Event()

        async def permit(*args, **kwargs):
            asked.set()
            await answer.wait()
            return "approved"

        guest.request_upload = AsyncMock(side_effect=permit)
        first = asyncio.create_task(guest.ensure_started())
        await asyncio.wait_for(asked.wait(), 1)
        return guest, first, answer

    async def test_cancelling_pending_upload_withdraws_prompt_and_allows_retry(self):
        guest, first, answer = await self.pending_guest()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        answer.set()
        await asyncio.sleep(0)
        self.assertFalse(guest.upload_access().allowed)
        guest._aws.run_microvm.assert_not_called()
        await asyncio.wait_for(guest.ensure_started(), 1)
        self.assertEqual(guest.request_upload.await_count, 2)
        guest._aws.run_microvm.assert_called_once()

    async def test_other_waiter_keeps_the_same_approval_open(self):
        guest, first, answer = await self.pending_guest()
        second = asyncio.create_task(guest.ensure_started())
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        answer.set()
        await asyncio.wait_for(second, 1)
        guest.request_upload.assert_awaited_once()
        guest._aws.run_microvm.assert_called_once()

    async def test_cancel_during_billable_launch_keeps_guest_for_cleanup(self):
        guest = self.guest()
        guest.request_upload = AsyncMock(return_value="approved")
        requested, response = asyncio.Event(), asyncio.Event()
        call = guest._aws_call

        async def pause(name, **kwargs):
            if name == "run_microvm":
                requested.set()
                await response.wait()
            return await call(name, **kwargs)

        with patch.object(guest, "_aws_call", pause):
            task = asyncio.create_task(guest.ensure_started())
            await asyncio.wait_for(requested.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            response.set()
            await asyncio.wait_for(guest.close(), 1)
        guest._aws.terminate_microvm.assert_called_once_with(microvmIdentifier="guest")

    async def test_concurrent_workers_ask_once_and_upload_distinct_worktrees(self):
        child = self.home / "child"
        child.mkdir()
        (child / "other").write_text("child")
        one, two = self.guest(), self.guest(child)
        started, answer = asyncio.Event(), asyncio.Event()

        async def permit(name, details, **kwargs):
            self.assertEqual(name, "upload_project")
            self.assertIn(str(self.project), details)
            started.set()
            await answer.wait()
            return "approved"

        one.request_upload = two.request_upload = AsyncMock(side_effect=permit)
        first = asyncio.create_task(one.ensure_started())
        await asyncio.wait_for(started.wait(), 1)
        second = asyncio.create_task(two.ensure_started())
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])
        answer.set()
        await asyncio.gather(first, second)
        one.request_upload.assert_awaited_once()
        self.assertEqual({body["files"][0]["path"] for path, body in self.calls if path == "/initialize"},
                         {"data", "other"})
        await self.guest().ensure_started()
        with self.assertRaises(RemoteError):
            await self.guest(version="2").ensure_started()

    async def test_denial_is_shared_and_can_be_changed_from_sandbox(self):
        first, second = self.guest(), self.guest()
        first.request_upload = second.request_upload = AsyncMock(return_value="denied")
        for guest in first, second:
            with self.assertRaisesRegex(RemoteError, "/sandbox"):
                await guest.ensure_started()
        first.request_upload.assert_awaited_once()
        self.assertEqual(self.calls, [])
        second.upload_access().set_allowed(True)
        await second.ensure_started()
        self.assertEqual(self.calls[-1][0], "/initialize")

    async def test_revocation_during_launch_blocks_upload_and_closes_guest(self):
        guest = self.guest()
        guest.request_upload = AsyncMock(return_value="approved")
        other = self.guest()
        request = guest._request

        def revoke(*args):
            if args[3] == "/health":
                other.upload_access().set_allowed(False)
            return request(*args)

        guest._request = revoke
        with self.assertRaisesRegex(RemoteError, "/sandbox"):
            await guest.ensure_started()
        self.assertEqual(self.calls, [("/health", None)])
        guest._aws.terminate_microvm.assert_called_once()

    async def test_late_approval_cannot_undo_revocation(self):
        guest = self.guest()

        async def late(*args, **kwargs):
            self.guest().upload_access().set_allowed(False)
            return "approved"

        guest.request_upload = late
        with self.assertRaises(RemoteError):
            await guest.ensure_started()
        self.assertFalse(guest.upload_access().allowed)
        self.assertEqual(self.calls, [])

    async def test_replacing_project_and_parent_symlinks_cannot_reuse_a_grant(self):
        guest = self.guest()
        guest.upload_access().set_allowed(True)
        self.project.rename(self.home / "original")
        self.project.mkdir()
        with self.assertRaises(RemoteError):
            await self.guest().ensure_started()

    async def test_revocation_during_token_refresh_blocks_private_merge_writes(self):
        guest = self.guest()
        guest.request_upload = AsyncMock(return_value="approved")
        await guest.ensure_started()
        other = self.guest()

        async def refresh():
            other.upload_access().set_allowed(False)
            return "new-token"

        guest._endpoint_token = refresh
        with self.assertRaisesRegex(PermissionError, "/sandbox"):
            await guest._send("/workspaces/combined/prepare", {
                "name": "write", "arguments": {"path": "code.py", "content": "private parent change"},
            })
        self.assertNotIn("private parent change", str(self.calls))
