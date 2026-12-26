from coding_agent import session_store
from coding_agent.checkout_preview import preview
from tests.test_session_worktrees import Repository, git


class CheckoutPreview(Repository):
    def test_preview_is_read_only_even_with_an_open_checkout(self):
        with self.start() as owner:
            (self.sub / "code.txt").write_text("changed\n")
            before = git(self.parent, "status", "--porcelain")
            worktrees = git(self.parent, "worktree", "list")
            event = preview(self.parent)
            self.assertEqual(event["type"], "changes")
            self.assertEqual(event["files"][0]["path"], "app/code.txt")
            self.assertIn("+changed", event["files"][0]["text"])
            self.assertFalse(event["files"][0]["owned"])
            self.assertEqual(git(self.parent, "status", "--porcelain"), before)
            self.assertEqual(git(self.parent, "worktree", "list"), worktrees)
            with self.assertRaises(FileNotFoundError):
                session_store.read(owner.id)

    def test_unavailable_workspace_is_distinct_from_a_clean_checkout(self):
        self.assertEqual(preview(self.parent)["files"], [])
        self.assertTrue(preview(self.parent / "missing")["error"])
        self.assertFalse((self.home / "state").exists())
