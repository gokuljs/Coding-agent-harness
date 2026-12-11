from __future__ import annotations

import base64
import subprocess
import tempfile
import unittest
from pathlib import Path

from coding_agent.microvm_workspace import collect_workspace


class WorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def git(self, *arguments: str) -> None:
        subprocess.run(["git", *arguments], cwd=self.root, check=True, capture_output=True)

    def test_git_snapshot_keeps_working_tree_changes_and_safe_links(self) -> None:
        self.git("init", "-q")
        (self.root / ".gitignore").write_text("ignored\n")
        (self.root / "tracked.txt").write_text("before\n")
        (self.root / ".env").write_text("SECRET=private\n")
        self.git("add", ".gitignore", "tracked.txt", ".env")
        (self.root / "tracked.txt").write_text("after\n")
        (self.root / "new.txt").write_text("untracked\n")
        (self.root / "ignored").write_text("ignored\n")
        (self.root / ".npmrc").write_text("token=private\n")
        (self.root / ".env.example").write_text("SECRET=\n")
        (self.root / "inside").symlink_to("tracked.txt")
        (self.root / "outside").symlink_to("../private")
        files = {entry["path"]: entry for entry in collect_workspace(self.root)}
        self.assertEqual(set(files), {".gitignore", "tracked.txt", "new.txt", ".env.example", "inside"})
        self.assertEqual(base64.b64decode(files["tracked.txt"]["data"]), b"after\n")
        self.assertEqual(base64.b64decode(files["inside"]["data"]), b"tracked.txt")
        self.assertEqual(files["inside"]["kind"], "symlink")

    def test_non_git_workspace_excludes_generated_dependencies(self) -> None:
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "dependency").write_text("generated\n")
        (self.root / "run").write_text("#!/bin/sh\n")
        (self.root / "run").chmod(0o755)
        files = collect_workspace(self.root)
        self.assertEqual([(file["path"], file["mode"]) for file in files], [("run", 0o755)])
