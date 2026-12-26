"""Integration tests for the private copy used by Local task actions."""

import os
from unittest.mock import patch
import tempfile
import unittest
from pathlib import Path

from coding_agent.microvm_workspace import WorkspaceError
from coding_agent.task_workspace import TaskWorkspace


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "project"
        self.root.mkdir()
        self.task = TaskWorkspace(self.root)
        self.addCleanup(self.task.close)

    def test_working_copy_is_private_and_does_not_include_credentials_or_external_links(self):
        for name in (".env", ".env.local", "token.pem", ".git/config", ".ssh/key", ".cipher/memory/user.md"):
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("private")
        (self.root / "link").symlink_to("../not-in-project")
        (self.root / "hardlink").hardlink_to(self.root / ".env")
        (self.root / "source").write_text("visible")
        work = self.task.prepare()
        self.assertFalse(work.is_relative_to(self.root))
        self.assertEqual([p.name for p in work.rglob("*") if not p.is_dir()], ["source"])
        self.assertTrue(self.task.changes().empty)
        self.task.close()
        self.assertFalse(work.exists())

    def test_successful_actions_publish_only_the_checked_copy(self):
        work = self.task.prepare()
        (work / "new").mkdir()
        (work / "new" / "app").write_text("first")
        patch = self.task.changes()
        self.assertFalse(patch.needs_approval)
        self.assertIn("+first", patch.preview)
        self.assertFalse((self.root / "new").exists())
        (work / "new" / "app").write_text("not reviewed")
        patch.apply()
        published = self.root / "new" / "app"
        self.assertEqual(published.read_text(), "first")
        self.assertEqual(self.task.prepare(), work)
        self.assertEqual((work / "new" / "app").read_text(), "first")
        (work / "new" / "app").write_text("second")
        patch = self.task.changes()
        self.assertFalse(patch.needs_approval)
        patch.apply()
        self.assertEqual(published.read_text(), "second")

    def test_live_chats_keep_independent_versions_and_conflict_on_overlapping_edits(self):
        (self.root / "app").write_text("uncommitted")
        other = TaskWorkspace(self.root)
        self.addCleanup(other.close)
        first, second = self.task.prepare(), other.prepare()
        mine, theirs = self.task._before, other._before
        (first / "app").write_text("first chat")
        changes = self.task.changes()
        changes.apply()
        (self.root / "outside").write_text("user")
        mine.advance(self.root, changes._files, changes._created, changes._removed)
        with patch("coding_agent.task_workspace._scan", side_effect=AssertionError("rescanned source")):
            self.task.prepare(baseline=mine)
            other.prepare(baseline=theirs)
        self.assertEqual((first / "app").read_text(), "first chat")
        self.assertEqual((second / "app").read_text(), "uncommitted")
        self.assertFalse((first / "outside").exists())
        self.assertFalse((second / "outside").exists())
        (second / "app").write_text("second chat")
        with self.assertRaises(WorkspaceError):
            other.changes().apply()
        self.assertEqual((self.root / "app").read_text(), "first chat")

    def test_replaced_checkout_cannot_reuse_a_live_chat_snapshot(self):
        (self.root / "app").write_text("original")
        self.task.prepare()
        self.root.rename(self.root.parent / "previous")
        self.root.mkdir()
        replacement = TaskWorkspace(self.root)
        self.addCleanup(replacement.close)
        with self.assertRaises(WorkspaceError):
            replacement.prepare(baseline=self.task._before)
        self.assertFalse((replacement.path / "app").exists())

    def test_successive_turns_advance_only_published_entries_and_pin_new_directories(self):
        (self.root / "old").mkdir()
        (self.root / "old/file").write_text("obsolete")
        first = self.task.prepare()
        baseline = self.task._before
        (first / "old/file").unlink()
        (first / "old").rmdir()
        (first / "new").mkdir()
        (first / "new/app").write_text("published")
        changes = self.task.changes()
        changes.apply()
        baseline.advance(self.root, changes._files, changes._created, changes._removed)
        self.task.close()

        later = TaskWorkspace(self.root)
        self.addCleanup(later.close)
        work = later.prepare(baseline=baseline)
        self.assertFalse((work / "old").exists())
        self.assertEqual((work / "new/app").read_text(), "published")
        (work / "new/app").write_text("revised")
        changes = later.changes()
        changes.apply()
        (self.root / "new").rename(self.root / "moved")
        (self.root / "new").mkdir()
        (self.root / "new/app").write_text("revised")
        baseline.advance(self.root, changes._files, changes._created, changes._removed)
        later.prepare(baseline=baseline)
        self.assertEqual((work / "new/app").read_text(), "revised")
        (work / "new/app").write_text("third")
        with self.assertRaises(WorkspaceError):
            later.changes().apply()
        self.assertEqual((self.root / "new/app").read_text(), "revised")

    def test_late_create_collision_rolls_back_earlier_writes(self):
        path = self.task.prepare()
        (path / "first").write_text("agent")
        (path / "second").write_text("agent")
        original = os.link

        def race(source, target, **kwargs):
            if target == "second":
                (self.root / "second").write_text("user")
            return original(source, target, **kwargs)

        with patch("os.link", race), self.assertRaises(WorkspaceError):
            self.task.changes().apply()
        self.assertFalse((self.root / "first").exists())
        self.assertEqual((self.root / "second").read_text(), "user")

    def test_user_changes_between_preview_and_writeback_are_preserved(self):
        old = self.root / "old"
        old.write_text("mine")
        work = self.task.prepare()
        (work / "old").write_text("theirs")
        (work / "also").write_text("another")
        patch = self.task.changes()
        self.assertTrue(patch.needs_approval)
        old.write_text("newer")
        with self.assertRaises(WorkspaceError):
            patch.apply()
        self.assertEqual(old.read_text(), "newer")
        self.assertFalse((self.root / "also").exists())

    def test_deletion_requires_review_and_cancelled_actions_are_discarded(self):
        old = self.root / "old"
        old.write_text("keep")
        work = self.task.prepare()
        (work / "old").unlink()
        self.assertTrue(self.task.changes().needs_approval)
        self.assertEqual(old.read_text(), "keep")
        self.task.prepare()
        self.assertEqual((work / "old").read_text(), "keep")
        (work / "old").unlink()
        self.task.changes().apply()
        self.assertFalse(old.exists())

    def test_empty_directories_are_created_and_deletion_requires_review(self):
        work = self.task.prepare()
        (work / "a" / "b").mkdir(parents=True)
        patch = self.task.changes()
        self.assertFalse(patch.needs_approval)
        patch.apply()
        self.assertTrue((self.root / "a" / "b").is_dir())
        self.task.prepare()
        (work / "a" / "b").rmdir()
        patch = self.task.changes()
        self.assertTrue(patch.needs_approval)
        patch.apply()
        self.assertFalse((self.root / "a" / "b").exists())

    def test_protected_outputs_and_symlink_escapes_cannot_be_published(self):
        work = self.task.prepare()
        (work / ".env").write_text("forbidden")
        with self.assertRaises(WorkspaceError):
            self.task.changes()
        self.task.prepare()
        (work / "escape").symlink_to("../elsewhere")
        with self.assertRaises(WorkspaceError):
            self.task.changes()
        self.assertFalse((self.root / ".env").exists())
        self.assertFalse((self.root / "escape").is_symlink())

    def test_new_symlink_in_source_cannot_redirect_an_approved_write(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        work = self.task.prepare()
        (work / "src").mkdir()
        (work / "src" / "out").write_text("value")
        patch = self.task.changes()
        (self.root / "src").symlink_to(outside)
        with self.assertRaises(WorkspaceError):
            patch.apply()
        self.assertFalse((outside / "out").exists())

    def test_late_results_cannot_be_published_during_another_action(self):
        work = self.task.prepare()
        (work / "old").write_text("first action")
        patch = self.task.changes()
        self.task.prepare()
        with self.assertRaises(WorkspaceError):
            patch.apply()
        self.assertFalse((self.root / "old").exists())

    def test_directory_changed_during_review_cannot_partially_apply(self):
        source = self.root / "folder"
        source.mkdir()
        (source / "mine").write_text("keep")
        work = self.task.prepare()
        (work / "folder" / "mine").unlink()
        (work / "folder").rmdir()
        (work / "attempt").write_text("test")
        patch = self.task.changes()
        self.assertTrue(patch.needs_approval)
        (source / "concurrent").write_text("changed since review")
        with self.assertRaises(WorkspaceError):
            patch.apply()
        self.assertFalse((self.root / "attempt").exists())
        self.assertEqual((source / "mine").read_text(), "keep")

    def test_nested_parent_swap_before_writeback_cannot_overwrite_another_project(self):
        (self.root / "folder").mkdir()
        (self.root / "folder" / "mine").write_text("keep")
        work = self.task.prepare()
        (work / "folder" / "mine").write_text("changed")
        patch = self.task.changes()
        (self.root / "folder").rename(self.root / "old")
        (self.root / "folder").mkdir()
        (self.root / "folder" / "mine").write_text("keep")
        with self.assertRaises(WorkspaceError):
            patch.apply()
        self.assertEqual((self.root / "folder" / "mine").read_text(), "keep")
