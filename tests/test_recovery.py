import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_agent import recovery, session_store
from coding_agent.microvm_patch import PatchConflict, build_patch
from coding_agent.microvm_workspace import FileEntry, WorkspaceError
from coding_agent.task_workspace import TaskWorkspace


class RecoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state")}))
        self.root = self.home / "project"
        self.root.mkdir()
        self.key = "a" * 32
        self.patch = build_patch([], [FileEntry("file", 0o755, b"\x00\xff").wire("bin/tool")])

    async def test_guest_recovers_exact_binary_and_mode_only_after_approval(self):
        recovery.remember(self.key, self.root, self.patch, "Missing checks", guest_root=self.root.stat())
        saved = recovery.load(self.key, self.root)
        self.assertEqual(saved.reason, "Missing checks")
        self.assertEqual(saved.preview, self.patch.preview)
        self.assertFalse((self.root / "bin").exists())
        await saved.apply()
        tool = self.root / "bin/tool"
        self.assertEqual(tool.read_bytes(), b"\x00\xff")
        self.assertEqual(tool.stat().st_mode & 0o777, 0o755)
        tool.write_text("later")
        with self.assertRaises(PatchConflict):
            await saved.apply()
        self.assertEqual(tool.read_text(), "later")
        recovery.forget(self.key)
        self.assertIsNone(recovery.load(self.key, self.root))

    async def test_only_marked_writes_are_reconciled_and_fully_applied_ones_are_cleared(self):
        saved = recovery.remember(self.key, self.root, self.patch, "Review", guest_root=self.root.stat())
        await saved.apply()
        self.assertEqual(recovery.load(self.key, self.root).files, self.patch)
        recovery.mark_applying(self.key)
        self.assertIsNone(recovery.load(self.key, self.root))
        (self.root / "bin/tool").unlink()
        self.assertIsNone(recovery.load(self.key, self.root))

    async def test_interrupted_write_keeps_conflicts_and_only_reviews_unfinished_files(self):
        original = FileEntry("file", 0o644, b"old")
        updated = FileEntry("file", 0o644, b"new")
        files = build_patch([original.wire("edit"), original.wire("delete")],
                            [updated.wire("edit"), updated.wire("done"), updated.wire("next")])
        recovery.remember(self.key, self.root, files, "Review", guest_root=self.root.stat())
        recovery.mark_applying(self.key)
        (self.root / "done").write_bytes(updated.data)
        (self.root / "edit").write_text("user edit")
        saved = recovery.load(self.key, self.root)
        self.assertEqual([c.path for c in saved.files._changes], ["edit", "next"])
        self.assertFalse((self.root / "next").exists())
        with self.assertRaises(PatchConflict):
            await saved.apply()
        self.assertEqual((self.root / "edit").read_text(), "user edit")
        (self.root / "done").write_text("later")
        (self.root / "edit").write_bytes(original.data)
        await recovery.load(self.key, self.root).apply()
        self.assertEqual((self.root / "done").read_text(), "later")
        self.assertEqual((self.root / "next").read_bytes(), updated.data)

    async def test_interrupted_directory_changes_pin_new_parent_and_skip_removed_entries(self):
        (self.root / "old/sub").mkdir(parents=True)
        (self.root / "old/sub/file").write_text("old")
        work = TaskWorkspace(self.root)
        self.addCleanup(work.close)
        task = work.prepare()
        (task / "new/sub").mkdir(parents=True)
        (task / "old/sub/file").unlink()
        (task / "old/sub").rmdir()
        (task / "old").rmdir()
        changes = work.changes()
        recovery.remember(self.key, self.root, changes._files, "Review", local=changes)
        recovery.mark_applying(self.key)
        (self.root / "new").mkdir()
        (self.root / "old/sub/file").unlink()
        (self.root / "old/sub").rmdir()
        saved = recovery.load(self.key, self.root)
        self.assertEqual(saved.created, ("new/sub",))
        self.assertEqual(saved.removed, ("old",))
        self.assertTrue(saved.files.empty)
        (self.root / "new").rename(self.root / "moved")
        (self.root / "new").mkdir()
        with self.assertRaises(PatchConflict):
            await recovery.load(self.key, self.root).apply()
        self.assertTrue((self.root / "old").is_dir())
        self.assertFalse((self.root / "new/sub").exists())

    async def test_local_restores_empty_directories_and_checks_unreviewed_contents(self):
        (self.root / "obsolete").mkdir()
        (self.root / "obsolete/file").write_text("old")
        work = TaskWorkspace(self.root)
        folder = work.prepare()
        (folder / "obsolete/file").unlink()
        (folder / "obsolete").rmdir()
        (folder / "new/empty").mkdir(parents=True)
        changes = work.changes()
        recovery.remember(self.key, self.root, changes._files, "Review", local=changes)
        work.close()
        saved = recovery.load(self.key, self.root)
        self.assertEqual(saved.preview, changes.preview)
        extra = self.root / "obsolete/later"
        extra.write_text("keep")
        with self.assertRaises(PatchConflict):
            await saved.apply()
        self.assertEqual((self.root / "obsolete/file").read_text(), "old")
        extra.unlink()
        await saved.apply()
        self.assertTrue((self.root / "new/empty").is_dir())
        self.assertFalse((self.root / "obsolete").exists())

    async def test_replaced_parent_before_save_cannot_receive_local_changes(self):
        (self.root / "bin").mkdir()
        work = TaskWorkspace(self.root)
        self.addCleanup(work.close)
        (work.prepare() / "bin/tool").write_text("new")
        changes = work.changes()
        (self.root / "bin").rename(self.root / "old")
        (self.root / "bin").mkdir()
        recovery.remember(self.key, self.root, changes._files, "Conflict", local=changes)
        recovery.mark_applying(self.key)
        with self.assertRaises(PatchConflict):
            await recovery.load(self.key, self.root).apply()
        self.assertFalse((self.root / "bin/tool").exists())

    async def test_blocked_guests_and_replaced_roots_cannot_apply(self):
        recovery.remember(self.key, self.root, self.patch, "Guest isolation unavailable", blocked=True, guest_root=self.root.stat())
        with self.assertRaises(PatchConflict):
            await recovery.load(self.key, self.root).apply()
        self.root.rename(self.home / "old")
        self.root.mkdir()
        with self.assertRaises(PatchConflict):
            recovery.load(self.key, self.root)
        self.assertFalse((self.root / "bin").exists())

    def test_malformed_proposals_cannot_change_paths_modes_or_payloads(self):
        recovery.remember(self.key, self.root, self.patch, "Review", guest_root=self.root.stat())
        with session_store.connect() as db:
            original, = db.execute("SELECT payload FROM pending").fetchone()
        for field, value in (("path", "../outside"), ("path", ".env"), ("mode", 0o4777), ("data", "!")):
            with self.subTest(field=field):
                record = json.loads(original)
                record["after"][0][field] = value
                with session_store.connect() as db:
                    db.execute("UPDATE pending SET payload=?", (json.dumps(record),))
                with self.assertRaises(WorkspaceError):
                    recovery.load(self.key, self.root)
