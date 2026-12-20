"""Keep credential paths out of the Local copy, guest upload and writeback."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_agent.microvm_workspace import WorkspaceError, collect_workspace, decode_manifest
from coding_agent.task_workspace import TaskWorkspace


class WorkspaceCredentialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "project"
        self.root.mkdir()

    def test_personal_configs_and_aliased_keys_never_leave_the_host(self):
        for name in (
            ".git-credentials", ".docker/config.json", ".config/gcloud/account.db", ".config/gh/hosts.yml",
            "home/.config/cipher/registries.toml", ".local/state/cipher/trust", ".codex/auth.json",
            ".bash_history", ".envrc", "fixtures/id_ed25519", "service-account.json", "a/credentials.JSON",
        ):
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("private")
        (self.root / "link").symlink_to(".docker/config.json")
        (self.root / "alias").hardlink_to(self.root / ".git-credentials")
        visible = [".env.example", "auth.py", "credentials.py", "id_ed25519.pub"]
        for name in visible:
            (self.root / name).write_text("public")
        self.assertEqual(sorted(item["path"] for item in collect_workspace(self.root)), visible)
        task = TaskWorkspace(self.root)
        self.addCleanup(task.close)
        copy = task.prepare()
        self.assertEqual(sorted(p.name for p in copy.rglob("*") if p.is_file() or p.is_symlink()), visible)

    def test_private_files_cannot_be_injected_via_manifests_or_local_output(self):
        file = {"path": ".docker/config.json", "kind": "file", "mode": 0o644, "data": ""}
        with self.assertRaises(WorkspaceError):
            decode_manifest([file])
        task = TaskWorkspace(self.root)
        self.addCleanup(task.close)
        output = task.prepare() / file["path"]
        output.parent.mkdir()
        output.write_text("unsafe")
        with self.assertRaises(WorkspaceError):
            task.changes()

    def test_workspace_collection_does_not_launch_project_git(self):
        git = self.root / "git"
        git.write_text("#!/bin/sh\nexit 1\n")
        git.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(self.root)}):
            self.assertEqual([item["path"] for item in collect_workspace(self.root)], ["git"])
