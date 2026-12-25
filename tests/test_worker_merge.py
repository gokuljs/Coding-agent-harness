"""Exercise the worker protocol against real sibling checkouts, without a remote."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from coding_agent import worker
from coding_agent.sessions import read_snapshot
from coding_agent.tools import WorkspaceTools
from tests.test_session_conflicts import resolve
from tests.test_session_integration import publish
from tests.test_session_worktrees import Repository, git


class WorkerMerge(Repository):
    def setUp(self):
        super().setUp()
        self.main = self.enterContext(self.start(self.sub))
        self.main.set_busy(False)
        self.child = self.enterContext(self.start(self.sub))
        publish(self.child, "code.txt", "child\n")
        self.verify = self.enterContext(patch("coding_agent.merge_queue.verify_candidate",
                                              new=AsyncMock(return_value=True)))
        self.enterContext(patch("coding_agent.merge_queue.resolve_conflicts",
                                side_effect=lambda _, root, paths: resolve(root, paths), new_callable=Mock))
        self.enterContext(patch("coding_agent.merge_queue.RETRY_SECONDS", 0.01))

    def run_worker(self, on_event):
        read, write = os.pipe()
        reader = self.enterContext(os.fdopen(read, "rb"))
        writer = self.enterContext(os.fdopen(write, "wb", buffering=0))
        events = []

        def send(**data):
            writer.write((json.dumps(data) + "\n").encode())

        def emit(event):
            events.append(event)
            if not writer.closed and on_event(event, send):
                writer.close()

        async def run():
            with (patch.object(worker.sys, "stdin", SimpleNamespace(buffer=reader)),
                  patch.object(worker, "_emit", emit)):
                async with asyncio.timeout(15):
                    return await worker._run_session(None, WorkspaceTools(self.child.data.workspace),
                                                     None, None, {}, self.child)

        self.assertEqual(asyncio.run(run()), 0)
        return events

    def test_resumed_worker_retries_after_parent_becomes_idle(self):
        self.main.set_busy(True)

        def respond(event, send):
            if event.get("state") == "waiting":
                self.assertEqual((self.sub / "code.txt").read_text(), "base\n")
                self.main.set_busy(False)
            return event.get("state") == "integrated"

        events = self.run_worker(respond)
        self.verify.assert_awaited_once()
        self.assertEqual([e["state"] for e in events if e["type"] == "merge_state"],
                         ["waiting", "checking", "integrated"])
        self.assertEqual((self.sub / "code.txt").read_text(), "child\n")
        self.assertEqual(read_snapshot(self.child.id).integration, "integrated")

    def test_unverified_publications_never_enter_the_queue(self):
        self.child.data.publications["code.txt"].verified = False
        events = self.run_worker(lambda event, send: event.get("state") == "blocked")
        self.assertIn("verified", events[-1]["message"])
        self.verify.assert_not_awaited()
        self.assertEqual((self.sub / "code.txt").read_text(), "base\n")

    def conflict(self):
        (self.sub / "code.txt").write_text("parent\n")
        git(self.parent, "commit", "-qam", "Change the same line")

    def test_declined_merge_requires_new_checks_and_new_approval_on_retry(self):
        self.conflict()
        approvals = []

        def respond(event, send):
            if event["type"] == "approval_required":
                self.assertEqual(event["name"], "merge_conflict")
                self.assertNotIn("allow_all", event)
                self.assertIn("+parent and child", event["details"])
                approvals.append(event["approval_id"])
                send(type="approval", approval_id=approvals[-1], approved=len(approvals) == 2)
            if event.get("state") == "denied":
                self.assertEqual((self.sub / "code.txt").read_text(), "parent\n")
                send(type="merge")
            return event.get("state") == "integrated"

        self.run_worker(respond)
        self.assertEqual(self.verify.await_count, 2)
        self.assertEqual(len(set(approvals)), 2)
        self.assertEqual((self.sub / "code.txt").read_text(), "parent and child\n")

    def test_interrupted_approval_is_not_replayed_after_restart(self):
        self.conflict()
        self.run_worker(lambda event, send: event["type"] == "approval_required")
        self.assertEqual(read_snapshot(self.child.id).integration, "blocked")
        events = self.run_worker(lambda event, send: event.get("state") == "blocked")
        self.assertFalse(any(e["type"] == "approval_required" for e in events))
        self.assertEqual((self.sub / "code.txt").read_text(), "parent\n")

    def test_cancelling_private_checks_keeps_the_source_and_allows_an_explicit_retry(self):
        async def check(*args):
            if self.verify.await_count == 1:
                await asyncio.Future()
            return True

        self.verify.side_effect = check
        stopped = False

        def respond(event, send):
            nonlocal stopped
            if event.get("state") == "checking" and not stopped:
                stopped = True
                send(type="cancel_verification")
            if event.get("state") == "blocked":
                self.assertEqual((self.sub / "code.txt").read_text(), "base\n")
                self.assertEqual((self.child.data.workspace / "code.txt").read_text(), "child\n")
                send(type="merge")
            return event.get("state") == "integrated"

        self.run_worker(respond)
        self.assertEqual(self.verify.await_count, 2)
        self.assertEqual((self.sub / "code.txt").read_text(), "child\n")
