"""Offline integration tests of the guest task lifecycle and host/runner handshake."""

import os
import pwd
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

from coding_agent.microvm_runner import RequestError, Runner
from coding_agent.tools import WorkspaceToolError
from sandbox.package import package


class GuestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve() / "guest"

    def runner(self, account=None):
        runner = Runner(self.project, account)
        response = runner.initialize("token", {"files": []})
        self.addCleanup(runner.session.close)
        self.addCleanup(lambda: runner.session.run(runner.tools.runtime.close()))
        self.assertIs(response["isolation_verified"], False)
        return runner

    def execute(self, runner, call_id, name, args):
        runner.prepare("token", call_id, {"name": name, "arguments": args})
        runner.execute("token", call_id)
        deadline = time.monotonic() + 6
        while (status := runner.status("token", call_id))["state"] == "running":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        self.assertEqual(status["state"], "completed", status)

    def test_failed_probe_blocks_guest_commands_and_language_servers(self):
        with patch("coding_agent.microvm_isolation.private_network", side_effect=PermissionError("private info")):
            runner = self.runner(pwd.getpwuid(os.getuid()))
        self.assertEqual(runner.initialize("token", {}), {
            "ready": True, "isolation_verified": False, "isolation_failure": "network",
        })
        with self.assertRaisesRegex(RequestError, "isolation"):
            runner.prepare("token", "cmd", {"name": "bash", "arguments": {"command": "echo hi"}})
        with self.assertRaisesRegex(RequestError, "isolation"):
            runner.process("token", {"id": "verification", "action": "start", "argv": ["ls"], "cwd": "."})
        reply = runner.prepare("token", "edit", {"name": "write", "arguments": {"path": "a", "content": "x"}})
        self.assertFalse(reply["auto_eligible"])
        self.assertTrue(reply["approval"])

    def test_task_cleanup_keeps_only_requested_service_instance(self):
        runner = self.runner()
        command = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"]
        for key in ("web", "other"):
            self.execute(runner, key, "service", dict(action="start", name=key, argv=command, ready_text="ready"))
        runner.process("token", dict(action="start", id="verify", argv=command, cwd="."))
        runner.end_task("token", {"keep": ["web"]})
        self.assertEqual(set(runner.tools.runtime.services), {"web"})
        self.assertFalse(runner.session.children)
        runner.end_task("token", {"keep": []})
        self.assertEqual(set(runner.tools.runtime.services), {"web"})
        self.execute(runner, "stop", "service", dict(action="stop", name="web"))
        self.execute(runner, "again", "service", dict(action="start", name="web", argv=command, ready_text="ready"))
        runner.end_task("token", {"keep": []})
        self.assertFalse(runner.tools.runtime.services)

    def test_routine_and_exceptional_actions_are_classified_separately(self):
        runner = self.runner()
        runner.session.guard = Mock(ready=True)
        for name, args, expected in (
            ("write", {"path": "a", "content": "ok"}, True),
            ("verify_http", {"url": "http://127.0.0.1:9999"}, True),
            ("verify_http", {"url": "https://example.org"}, False),
            ("browser", {"url": "http://localhost:9999", "share_screenshot": True}, False),
        ):
            reply = runner.prepare("token", str(len(runner.calls)), {"name": name, "arguments": args})
            self.assertIs(reply["auto_eligible"], expected)
            self.assertTrue(reply["approval"])
        with self.assertRaises(RequestError):
            runner.prepare("token", "no", {"name": "browser", "arguments": {"url": "https://example.org"}})
        runner.end_task("token", {"keep": []})
        self.assertTrue(all(call.status["state"] == "failed" for call in runner.calls.values()))

    def test_deletion_requires_fresh_review_of_a_real_workspace_entry(self):
        runner = self.runner()
        target = self.project / "source.py"
        target.write_text("original")
        req = {"name": "delete", "arguments": {"path": "source.py"}}
        review = runner.prepare("token", "delete", req)
        self.assertFalse(review["auto_eligible"])
        self.assertIn("source.py", review["approval"])
        target.write_text("replaced")
        with self.assertRaisesRegex(WorkspaceToolError, "changed"):
            runner.session.run(runner.calls["delete"].prepared.execute())
        self.assertEqual(target.read_text(), "replaced")
        self.execute(runner, "fresh", "delete", req["arguments"])
        self.assertFalse(target.exists())
        for unsafe in ("../parent", ".git/config", ".aws/credentials", ".cipher/memory/index.md"):
            with self.subTest(path=unsafe), self.assertRaises((WorkspaceToolError, RequestError)):
                runner.prepare("token", "no", {"name": "delete", "arguments": {"path": unsafe}})

    def test_guest_generated_credentials_and_memory_stay_out_of_snapshots_and_diffs(self):
        runner = self.runner()
        for path in (".env.local", ".aws/credentials", ".config/gh/hosts.yml", ".cipher/memory/test.md",
                     "client.pem", "source.py"):
            target = runner.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixture")
        snapshot = runner.workspace("token")
        self.assertEqual([entry["path"] for entry in snapshot["files"]], ["source.py"])

    def test_runner_archive_includes_the_boundary_and_dependencies(self):
        artifact = self.project.parent / "image.zip"
        package(artifact)
        with ZipFile(artifact) as archive:
            for name in ("isolation", "download", "registry", "policy"):
                self.assertIn(f"coding_agent/microvm_{name}.py", archive.namelist())
            for package_name in (b"iproute", b"util-linux", b"libseccomp"):
                self.assertIn(package_name, archive.read("Dockerfile"))

    def test_packaged_guest_can_fingerprint_a_checker_without_host_modules(self):
        artifact = self.project.parent / "image.zip"
        package(artifact)
        probe = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from coding_agent.feedback.permissions import VerificationCommand
VerificationCommand.local(Path.cwd(), ["echo"], Path.cwd(), search_path="/usr/bin:/bin")
"""
        result = subprocess.run([sys.executable, "-IS", "-c", probe, str(artifact)], cwd=artifact.parent,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
