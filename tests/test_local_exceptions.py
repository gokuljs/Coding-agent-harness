"""One-action exceptions cannot expand permissions for following calls."""

import asyncio
import os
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
from coding_agent.local_services import LocalServices
from coding_agent.native_sandbox import IsolationError
from coding_agent.replay import replay
from coding_agent.sandbox_status import monitor_sandboxes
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

    async def test_missing_isolation_explains_why_only_manual_edits_are_available(self):
        with patch("coding_agent.local_actions.NativeSandbox.verify", side_effect=IsolationError("No private network")):
            request = await self.actions.prepare("write", {"path": "file", "content": "review"})
            self.assertFalse(request.auto_eligible)
            self.assertIn("No private network", request.approval)
            self.assertFalse((self.root / "file").exists())
            with self.assertRaisesRegex(WorkspaceToolError, "No private network"):
                await self.actions.prepare("bash", {"command": "true"})

    async def test_failed_specialist_probe_takes_precedence_over_verified_sandboxes(self):
        child = LocalActions(self.tools, self.fail)
        self.addAsyncCleanup(child.end_task)
        events = []
        with monitor_sandboxes(events.append):
            with patch("coding_agent.native_sandbox.NativeSandbox.verify", side_effect=IsolationError("blocked")):
                with self.assertRaises(WorkspaceToolError):
                    await asyncio.create_task(child.prepare("bash", {"command": "true"}))
            with patch("coding_agent.native_sandbox.NativeSandbox.verify", return_value=None):
                await self.actions.prepare("bash", {"command": "true"})
            self.assertEqual([e["status"] for e in events], ["pending", "checking", "blocked"])
            await child.end_task()
            self.assertEqual(events[-1]["status"], "verified")
            await self.actions.end_task()
            self.assertEqual(events[-1]["status"], "pending")

    async def test_service_isolation_clears_when_unlaunched_service_is_discarded(self):
        services = LocalServices(self.root)
        self.addAsyncCleanup(services.close)
        events = []
        with monitor_sandboxes(events.append), patch("coding_agent.native_sandbox.NativeSandbox.verify"):
            await services.prepare("service", dict(name="web", action="start", argv=["echo", "ok"], ready_text="ok"))
            self.assertEqual([e["status"] for e in events], ["pending", "checking", "verified"])
            await services.end_task()
            self.assertEqual(events[-1]["status"], "pending")

    async def test_external_file_access_requires_a_new_approval_for_every_call(self):
        file = self.base / "notes.txt"
        for name, args, expected in (
            ("write", {"content": "alpha"}, "alpha"),
            ("edit", {"old_text": "alpha", "new_text": "beta"}, "beta"),
            ("read", {}, "beta"),
        ):
            with self.subTest(name=name):
                request = await self.actions.prepare(name, {"path": str(file), **args})
                self.assertIn(str(file), request.approval)
                self.assertIn("outside", request.approval)
                self.assertFalse(request.auto_eligible)
                if name == "read":
                    self.assertNotIn("beta", request.approval)
                result = await request.execute()
                self.assertEqual(file.read_text(), expected)
                if name == "read":
                    self.assertIn("beta", result)
                with self.assertRaises(WorkspaceToolError):
                    await request.execute()

    async def test_external_approval_is_bound_to_the_original_path_and_file(self):
        file = self.base / "notes.txt"
        file.write_text("alpha")
        write = await self.actions.prepare("write", {"path": str(file), "content": "beta"})
        file.write_text("changed manually")
        with self.assertRaises(WorkspaceToolError):
            await write.execute()
        self.assertEqual(file.read_text(), "changed manually")
        directory = self.base / "docs"
        directory.mkdir()
        new = await self.actions.prepare("write", {"path": str(directory / "notes.txt"), "content": "beta"})
        directory.rename(self.base / "moved")
        directory.symlink_to(self.base)
        with self.assertRaises(WorkspaceToolError):
            await new.execute()
        self.assertEqual(file.read_text(), "changed manually")

    async def test_single_file_exceptions_block_secrets_link_and_parent_traversal(self):
        blocked = (
            ".git/config", ".ssh/id_rsa", ".env.dev", ".config/cipher/registries.toml",
            ".local/state/cipher/trust", ".cipher/memory/project.md", "token.pem", ".aws/credentials",
            ".git-credentials", ".docker/config.json", "credentials.json", ".config/gcloud/account.db",
            "../notes", "linked", "linked-dir/name", "aliased",
        )
        secret = self.base / ".env"
        secret.write_text("TOKEN=private")
        for root in (self.root, self.base):
            (root / "linked").symlink_to(secret)
            (root / "linked-dir").symlink_to(self.base)
            os.link(secret, root / "aliased")
            for sensitive in (".git-credentials", ".docker/config.json", "credentials.json", ".config/gcloud/account.db"):
                file = root / sensitive
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("private")
            for name in blocked:
                path = name if root == self.root else str(root / name)
                with self.subTest(path=path), self.assertRaises(WorkspaceToolError):
                    read = await self.actions.prepare("read", {"path": path})
                    await read.execute()

    async def test_search_only_sees_filtered_files_and_ignores_project_tools(self):
        (self.root / "visible.txt").write_text("needle")
        (self.root / "secret.pem").write_text("needle")
        (self.root / "credentials.json").write_text("needle")
        (self.root / "link.txt").symlink_to(self.root / "secret.pem")
        os.link(self.root / "secret.pem", self.root / "alias.txt")
        marker = self.base / "ran"
        for name in ("git", "rg"):
            executable = self.root / name
            executable.write_text(f"#!/bin/sh\necho unsafe > {shlex.quote(str(marker))}\n")
            executable.chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"}):
            for name, pattern in (("grep", "needle"), ("glob", "*.txt"), ("glob", "*.pem")):
                search = await self.actions.prepare(name, {"pattern": pattern})
                self.assertIsNone(search.approval)
                found = await search.execute()
                self.assertFalse(marker.exists())
                if pattern == "*.pem":
                    self.assertEqual(found, "No matches.")
                else:
                    self.assertIn("visible.txt", found)
                    self.assertNotIn("alias.txt", found)
                    self.assertNotIn("link.txt", found)
                    self.assertNotIn("secret.pem", found)
                    self.assertNotIn("credentials.json", found)

    async def test_search_cannot_fall_back_to_unfiltered_files(self):
        with patch.object(self.actions, "_start", side_effect=PermissionError):
            for name in ("grep", "glob"):
                with self.assertRaises(WorkspaceToolError):
                    await self.actions.prepare(name, {"pattern": "x"})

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
