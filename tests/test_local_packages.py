"""Successful package installs stay in a task without modifying the checkout."""

import tempfile
import unittest
from pathlib import Path

from coding_agent.local_actions import LocalActions
from coding_agent.microvm_workspace import WorkspaceError
from coding_agent.task_workspace import TaskWorkspace
from coding_agent.tools import WorkspaceToolError, WorkspaceTools


class TaskPackages(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        (self.root / "web").mkdir()

        async def deny(preview):
            return False

        self.actions = LocalActions(WorkspaceTools(self.root), deny)
        self.addAsyncCleanup(self.actions.end_task)

    async def shell(self, command):
        tool = await self.actions.prepare("bash", {"command": command})
        return await tool.execute()

    async def test_replacing_the_project_before_the_first_copy_is_rejected(self):
        self.root.rename(self.base / "old")
        self.root.mkdir()
        with self.assertRaises(WorkspaceError):
            await self.actions.prepare("write", {"path": "file", "content": "other project"})

    async def test_successful_packages_available_to_following_commands_and_disposable_checks(self):
        installed = await self.shell("mkdir -p web/node_modules/pkg .venv/lib; "
                                     "echo dep > web/node_modules/pkg/main; echo library > .venv/lib/module")
        self.assertEqual(installed.exit_code, 0, installed)
        self.assertFalse((self.root / "web/node_modules").exists())
        self.assertFalse((self.root / ".venv").exists())
        change = await self.actions.prepare("write", {"path": "main", "content": "source"})
        await change.execute()
        check = TaskWorkspace(self.root, dependencies=self.actions.dependencies)
        self.addCleanup(check.close)
        copy = check.prepare()
        self.assertEqual((copy / "web/node_modules/pkg/main").read_text(), "dep\n")
        (copy / ".venv/lib/module").write_text("checker mutation")
        result = await self.shell("cat web/node_modules/pkg/main .venv/lib/module")
        self.assertEqual(result.stdout, "dep\nlibrary\n")
        await self.actions.end_task()
        self.assertEqual((await self.shell("test ! -e web/node_modules && test ! -e .venv")).exit_code, 0)

    async def test_failed_and_declined_commands_never_advance_packages(self):
        package = self.root / "web/node_modules/dep"
        package.parent.mkdir()
        package.write_text("host")
        (self.root / "keep").write_text("keep")
        self.assertEqual((await self.shell("echo approved > web/node_modules/dep")).exit_code, 0)
        self.assertEqual((await self.shell("echo failed > web/node_modules/dep; exit 1")).exit_code, 1)
        with self.assertRaises(WorkspaceToolError):
            await self.shell("echo denied > web/node_modules/dep; rm keep")
        self.assertEqual((await self.shell("cat web/node_modules/dep")).stdout, "approved\n")
        self.assertEqual((await self.shell("rm -r web/node_modules")).exit_code, 0)
        self.assertEqual((await self.shell("test ! -d web/node_modules")).exit_code, 0)
        self.assertEqual(package.read_text(), "host")

    async def test_writeback_conflict_discards_the_proposed_install(self):
        self.assertEqual((await self.shell("mkdir node_modules; echo ok > node_modules/dep")).exit_code, 0)
        task = self.actions.work
        copy = task.prepare()
        (copy / "node_modules/dep").write_text("conflicting install")
        (copy / "lock.json").write_text("conflicting lock")
        changes = task.changes(retain_dependencies=True)
        (self.root / "lock.json").write_text("edited by user")
        with self.assertRaises(WorkspaceError):
            changes.apply()
        self.assertEqual((await self.shell("cat node_modules/dep")).stdout, "ok\n")
        self.assertEqual((self.root / "lock.json").read_text(), "edited by user")

    async def test_saved_packages_are_filtered_and_do_not_restore_into_replaced_parents(self):
        result = await self.shell("mkdir web/node_modules; cd web/node_modules; "
                                  "echo ok > main; echo private > .npmrc; ln -s /etc/hosts outside")
        self.assertEqual(result.exit_code, 0, result)
        result = await self.shell("cd web/node_modules && test -f main && test ! -e .npmrc && test ! -L outside")
        self.assertEqual(result.exit_code, 0, result)
        (self.root / "web").rmdir()
        (self.root / "web").symlink_to(self.base)
        self.assertEqual((await self.shell("test ! -e web/node_modules")).exit_code, 0)
        self.assertFalse((self.base / "node_modules").exists())
