"""Dependencies are inputs in the sandbox and never published to the checkout."""

import tempfile
import unittest
from pathlib import Path

from coding_agent.task_workspace import TaskWorkspace


class TaskDependenciesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.tool = Path("web/node_modules/pkg/tool")
        bin_dir = self.root / "web/node_modules/.bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "run").symlink_to("../pkg/tool")
        (self.root / self.tool).parent.mkdir()
        (self.root / self.tool).write_text("runner")
        (self.root / self.tool).chmod(0o755)
        (self.root / ".venv/lib").mkdir(parents=True)
        (self.root / ".venv/lib/module.py").write_text("library")
        self.task = TaskWorkspace(self.root)
        self.addCleanup(self.task.close)

    def test_tool_links_stay_inside_private_copy_and_changes_do_not_persist(self):
        work = self.task.prepare()
        tool = work / "web/node_modules/.bin/run"
        self.assertEqual(tool.resolve(), work / self.tool)
        self.assertEqual(tool.read_text(), "runner")
        self.assertTrue(tool.stat().st_mode & 0o100)
        self.assertEqual((work / ".venv/lib/module.py").read_text(), "library")
        tool.write_text("mutation")
        self.assertTrue(self.task.changes().empty)
        self.assertEqual((self.root / self.tool).read_text(), "runner")
        self.task.prepare()
        self.assertEqual(tool.read_text(), "runner")

    def test_dependencies_cannot_import_credentials_or_escape_through_symlinks(self):
        package = self.root / self.tool.parent
        (package / ".npmrc").write_text("secret")
        (package / "private").symlink_to(".npmrc")
        (package / "outside").symlink_to("../../../../outside")
        work = self.task.prepare()
        self.assertEqual([p.name for p in (work / self.tool.parent).iterdir()], ["tool"])

    def test_source_only_actions_can_omit_dependencies_and_generated_outputs(self):
        work = self.task.prepare(dependencies=False)
        self.assertFalse((work / ".venv").exists())
        self.assertFalse((work / self.tool).exists())
        (work / "dist").mkdir()
        (work / "dist/report.json").write_text("generated")
        self.assertTrue(self.task.changes().empty)

    def test_personal_settings_stay_out_of_a_home_directory_workspace(self):
        for path in (".config/cipher/registries.toml", ".local/state/cipher/trust/grant"):
            file = self.root / path
            file.parent.mkdir(parents=True)
            file.write_text("personal")
        work = self.task.prepare()
        self.assertFalse((work / ".config/cipher/registries.toml").exists())
        self.assertFalse((work / ".local/state/cipher/trust").exists())

    def test_nested_package_dependencies_survive_while_private_hard_links_do_not(self):
        package = self.root / self.tool.parent
        nested = package / "node_modules/transitive"
        nested.mkdir(parents=True)
        (nested / "entry.js").write_text("ok")
        secret = self.root / ".env"
        secret.write_text("secret")
        (package / "alias").hardlink_to(secret)
        work = self.task.prepare()
        self.assertFalse((work / self.tool.parent / "alias").exists())
        self.assertEqual((work / self.tool.parent / "node_modules/transitive/entry.js").read_text(), "ok")
