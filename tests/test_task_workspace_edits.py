"""Edits protected across a sequence of actions in one Local task."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from coding_agent import task_edits


class TaskEditsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "a file"

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def commit(self, content):
        self.git("init", "-q")
        self.path.write_bytes(content)
        self.git("add", self.path.name)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "Initial")

    def test_staged_and_unstaged_lines_remain_protected_after_agent_insertions(self):
        self.commit(b"a\nb\nc\nd\n")
        self.path.write_bytes(b"a\nB\nc\nd\n")
        self.git("add", self.path.name)
        before = b"a\nB\nc\nD\n"
        self.path.write_bytes(before)
        edits = task_edits.TaskEdits(self.root)
        file = self.path.name
        after = b"added\n" + before
        self.assertFalse(edits.needs_review(file, before, after))
        edits.applied(file, before, after)
        self.assertFalse(edits.needs_review(file, after, after.replace(b"added", b"test")))
        self.assertFalse(edits.needs_review(file, after, after.replace(b"c", b"C")))
        self.assertTrue(edits.needs_review(file, after, after.replace(b"B", b"b")))
        self.assertTrue(edits.needs_review(file, after, after.replace(b"D", b"d")))

    def test_reinserting_deleted_user_line_requires_approval(self):
        self.commit(b"a\nb\nc\n")
        self.path.write_bytes(b"a\nc\n")
        edits = task_edits.TaskEdits(self.root)
        self.assertTrue(edits.needs_review(self.path.name, b"a\nc\n", b"a\nb\nc\n"))
        self.assertFalse(edits.needs_review(self.path.name, b"a\nc\n", b"a\nc\nd\n"))

    def test_staged_or_unstaged_deletion_cannot_be_undone_automatically(self):
        self.commit(b"old")
        self.path.unlink()
        for stage in [False, True]:
            if stage:
                self.git("add", "-u")
            edits = task_edits.TaskEdits(self.root)
            self.assertTrue(edits.needs_review(self.path.name, None, b"replacement"))

    def test_new_agent_file_can_be_modified_until_user_edits_it(self):
        edits = task_edits.TaskEdits(self.root)
        self.assertFalse(edits.needs_review("new", None, b"a\nb\n"))
        edits.applied("new", None, b"a\nb\n")
        self.assertFalse(edits.needs_review("new", b"a\nb\n", b"a\nB\n"))
        self.assertTrue(edits.needs_review("new", b"user\nb\n", b"a\nB\n"))
        self.assertFalse(edits.needs_review("new", b"user\nb\n", b"user\nB\n"))
        self.assertTrue(edits.needs_review("new", None, b"recreate"))

    def test_existing_untracked_files_and_binary_replacements_need_review(self):
        self.commit(b"\x00\x01")
        edits = task_edits.TaskEdits(self.root)
        self.assertTrue(edits.needs_review("other", b"draft", b"rewrite"))
        self.assertTrue(edits.needs_review(self.path.name, b"\x00\x01", b"new"))
        self.assertTrue(edits.needs_review("existing", b"old", None))

    def test_repeated_lines_cannot_hide_a_replacement_of_user_text(self):
        self.commit(b"a\nb\nb\n")
        before = b"a\na\nb\n"
        self.path.write_bytes(before)
        edits = task_edits.TaskEdits(self.root)
        self.assertTrue(edits.needs_review(self.path.name, before, b"a\nc\nb\n"))
