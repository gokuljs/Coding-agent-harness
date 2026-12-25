import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from coding_agent.feedback.execution.remote import RemoteProcesses
from coding_agent.feedback.permissions import TrustStore
from coding_agent.microvm import MicroVMTools
from coding_agent.microvm_workspace import FileEntry, collect_workspace, decode_manifest
from coding_agent.tools import WorkspaceTools
from coding_agent.worker import create_session
from tests.test_session_integration import publish
from tests.test_session_worktrees import git


class MergeChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = root
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(root / "config")))
        self.owner = root / "session"
        self.tree = root / "candidate"
        self.owner.mkdir()
        self.tree.mkdir()
        (self.tree / ".cipher").mkdir()
        (self.tree / "pyproject.toml").touch()
        self.config = self.tree / ".cipher" / "feedback.toml"
        self.source = self.tree / "code.py"
        self.source.write_text("combined")
        check = 'from pathlib import Path; p=Path("code.py"); assert p.read_text()=="combined"; p.write_text("isolated")'
        self.config.write_text('[feedback]\ndiscovery="manual"\n[build]\ntrigger="always"\ncommand='
                               + json.dumps(["python", "-IS", "-c", check]))
        self.events = []
        self.accept = True
        self.on_approval = None
        self.saved = SimpleNamespace(data=SimpleNamespace(execution="local", workspace=self.owner,
                                                         original_workspace=self.owner))
        self.session = self.create(WorkspaceTools(self.owner))

    def create(self, tools):
        def emit(event):
            self.events.append(event)
            if event["type"] == "approval_required":
                if self.on_approval:
                    self.on_approval()
                asyncio.create_task(session.handle({"type": "approval", "approved": self.accept,
                                                    "approval_id": event["approval_id"]}))

        session = create_session(None, tools, emit)
        session.trust = TrustStore(self.home / "trust")
        session.enable_supervision({})
        self.addAsyncCleanup(session.close)
        return session

    async def verify(self, paths=None):
        from coding_agent.merge_checks import verify_candidate
        async with asyncio.timeout(15):
            return await verify_candidate(self.session, {}, self.saved, self.tree, paths or ["code.py"])

    async def test_local_check_runs_on_fresh_isolated_copy_and_cannot_publish_checker_writes(self):
        original = self.session.verification
        self.assertTrue(await self.verify(), self.events)
        self.assertEqual(self.source.read_text(), "combined")
        self.assertIs(self.session.verification, original)
        self.assertEqual(self.session.feedback.state.revision, 0)
        self.assertIn("verification", [ev["name"] for ev in self.events if ev["type"] == "approval_required"])
        self.source.write_text("would fail in combination")
        self.assertFalse(await self.verify())
        self.assertTrue(any(ev.get("status") == "failed" for ev in self.events))

    async def test_denied_missing_disabled_and_stale_checks_block_the_merge(self):
        self.accept = False
        self.assertFalse(await self.verify())
        self.accept = True
        self.assertFalse(await self.verify(["README.md"]))
        self.assertFalse(await self.verify(["code.py", "unsupported.xyz"]))
        self.on_approval = lambda: (self.tree / "other").write_text("changed")
        self.assertFalse(await self.verify())
        self.config.write_text("[verification]\nenabled=false")
        self.assertFalse(await self.verify())

    async def test_a_real_combined_tree_passes_the_same_fresh_verification_gate(self):
        from coding_agent.integration import integrate
        from coding_agent.merge_checks import verify_candidate
        from coding_agent.sessions import open_session

        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home / "state")))

        def prepare():
            self.source.write_text("initial")
            git(self.tree, "init", "-q", "-b", "main")
            git(self.tree, "add", ".")
            git(self.tree, "commit", "-qm", "Initial")
            owner = self.enterContext(open_session({}, workspace=self.tree))
            child = self.enterContext(open_session({}, workspace=self.tree, parallel=True))
            owner.set_busy(False)
            publish(child, "code.py", "combined")
            return child

        child = await asyncio.to_thread(prepare)
        session = self.create(WorkspaceTools(child.data.workspace))

        async def verify(workspace, paths):
            return await verify_candidate(session, {}, child, workspace, paths)

        result = await integrate(child, verify)
        self.assertEqual(result.status, "integrated", result.message)
        self.assertEqual(self.source.read_text(), "combined")

    def guest(self):
        self.saved.data.execution = "microvm"
        remote = MicroVMTools(self.owner, "region", "arn:aws:lambda:region:image", "1")
        self.session = self.create(remote)
        remote.upload_access().set_allowed(True)
        remote.ensure_started = AsyncMock()
        remote._isolated = True
        self.files = decode_manifest(collect_workspace(self.tree))
        self.files["code.py"] = FileEntry("file", 0o644, b"old")
        self.actions = []

        async def send(path, payload=None):
            if path == "/workspace":
                return {"files": [entry.wire(name) for name, entry in self.files.items()]}
            if path == "/process":
                self.actions.append(payload["action"])
                if payload["action"] == "fingerprint":
                    return {"digest": "digest"}
                if payload["action"] == "start":
                    return {"pid": 42, "returncode": 0 if self.files["code.py"].data == b"combined" else 1}
                if payload["action"] == "read":
                    return {"data": ""}
                return {}
            raise AssertionError(path)

        async def prepare(name, arguments):
            self.actions.append(name)

            async def apply():
                self.files[arguments["path"]] = FileEntry("file", 0o644, arguments["content"].encode())
                return "written"

            return SimpleNamespace(approval="Write the updated file", execute=apply)

        self.fork = MicroVMTools(self.owner, remote.region, remote.image, remote.version)
        self.fork._isolated = True
        self.fork._parent = remote
        self.fork._send = send
        self.fork.processes = RemoteProcesses(self.fork._commands_ready, send)
        self.fork.prepare = prepare
        self.fork.discard_workspace = AsyncMock()
        self.fork.original_upload = [entry.wire(name) for name, entry in self.files.items()]
        remote.fork_workspace = AsyncMock(return_value=self.fork)
        self.enterContext(patch("coding_agent.feedback.session.LocalChecks", side_effect=AssertionError("local fallback")))
        return remote

    async def test_aws_checks_use_the_exact_combined_guest_and_discard_it(self):
        self.guest()
        self.assertTrue(await self.verify(), self.events)
        self.assertIn("write", self.actions)
        self.assertIn("start", self.actions)
        self.fork.discard_workspace.assert_awaited_once()
        self.assertEqual(self.source.read_text(), "combined")

    async def test_revocation_and_missing_isolation_block_the_guest_before_writes(self):
        remote = self.guest()
        access = remote.upload_access()
        access.set_allowed(False)
        self.assertFalse(await self.verify())
        self.assertEqual(self.actions, [])
        access.set_allowed(True)
        self.fork._isolated = False
        self.assertFalse(await self.verify())
        self.assertEqual(self.actions, [])

    async def test_revocation_at_approval_blocks_execution(self):
        remote = self.guest()
        self.on_approval = lambda: remote.upload_access().set_allowed(False)
        self.assertFalse(await self.verify())
        self.assertNotIn("start", self.actions)
        self.assertEqual(self.files["code.py"].data, b"old")

    async def test_changed_guest_snapshot_never_counts_as_verified(self):
        self.guest()
        self.files["code.py"] = FileEntry("file", 0o644, b"combined")
        self.on_approval = lambda: self.files.update(extra=FileEntry("file", 0o644, b"outside"))
        self.assertFalse(await self.verify())
        self.fork.discard_workspace.assert_awaited_once()

    async def test_mismatched_execution_mode_never_falls_back(self):
        self.saved.data.execution = "microvm"
        self.assertFalse(await self.verify())
        self.assertFalse(self.events)
