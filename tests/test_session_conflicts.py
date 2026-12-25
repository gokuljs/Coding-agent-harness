import asyncio

from coding_agent.sessions import read_snapshot
from tests.test_session_integration import integrate, publish
from tests.test_session_worktrees import Repository, git


async def resolve(root, paths):
    (root / paths[0]).write_text("parent and child\n")
    return True


async def accept(preview):
    return True


class ConflictReview(Repository):
    def setUp(self):
        super().setUp()
        self.main = self.enterContext(self.start(self.sub))
        self.main.set_busy(False)
        self.child = self.enterContext(self.start(self.sub))
        publish(self.child, "code.txt", "child\n")
        (self.sub / "code.txt").write_text("parent\n")
        git(self.parent, "add", "app")
        git(self.parent, "commit", "-qm", "Parent edits the same line")
        self.head = git(self.parent, "rev-parse", "HEAD")

    def unchanged(self):
        self.assertEqual(git(self.parent, "rev-parse", "HEAD"), self.head)
        self.assertEqual((self.sub / "code.txt").read_text(), "parent\n")
        self.assertEqual((self.child.data.workspace / "code.txt").read_text(), "child\n")
        self.assertEqual(git(self.parent, "worktree", "list", "--porcelain").count("worktree "), 2)

    def test_separate_approval_after_verifying_isolated_conflict_resolution(self):
        sequence = []

        async def resolver(root, paths):
            self.assertNotIn(root, (self.sub, self.child.data.workspace))
            self.assertEqual(paths, ["code.txt"])
            conflict = (root / "code.txt").read_text()
            self.assertIn("parent\n", conflict)
            self.assertIn("child\n", conflict)
            self.assertIn("<<<<<<<", conflict)
            sequence.append("resolve")
            return await resolve(root, paths)

        async def verify(root, paths):
            self.assertEqual(paths, ["code.txt"])
            self.assertEqual((root / "code.txt").read_text(), "parent and child\n")
            sequence.append("verify")
            return True

        async def approve(preview):
            self.assertIn("main", preview)
            self.assertIn(self.child.id, preview)
            self.assertIn("-parent", preview)
            self.assertIn("+parent and child", preview)
            self.assertEqual((self.sub / "code.txt").read_text(), "parent\n")
            sequence.append("approve")
            return True

        outcome = integrate(self.child, verify, resolve=resolver, approve=approve)
        self.assertEqual(outcome.status, "integrated", outcome.message)
        self.assertEqual(sequence, ["resolve", "verify", "approve"])
        self.assertEqual((self.sub / "code.txt").read_text(), "parent and child\n")
        self.assertEqual(git(self.parent, "rev-parse", "HEAD"), self.child.data.tested_commit)
        self.assertEqual((self.child.data.workspace / "code.txt").read_text(), "child\n")

    def test_decline_and_cancel_require_fresh_review_on_retry(self):
        async def decline(_):
            return False

        async def cancel(_):
            raise asyncio.CancelledError

        self.assertEqual(integrate(self.child, resolve=resolve, approve=decline).status, "denied")
        self.assertEqual(read_snapshot(self.child.id).integration, "denied")
        self.unchanged()
        with self.assertRaises(asyncio.CancelledError):
            integrate(self.child, resolve=resolve, approve=cancel)
        self.unchanged()
        self.assertEqual(integrate(self.child, resolve=resolve, approve=accept).status, "integrated")

    def test_unexpected_edits_unresolved_files_and_failed_checks_never_request_approval(self):
        for cause in ("outside", "markers", "failed", "declined", "staged"):
            async def attempt(root, paths):
                if cause == "declined":
                    return False
                if cause == "markers":
                    return True
                if cause in ("outside", "staged"):
                    (root / "other").write_text("irrelevant")
                    if cause == "staged":
                        git(root, "add", "other")
                return await resolve(root, paths)

            async def verify(root, paths):
                self.assertEqual(cause, "failed")
                return False

            async def approve(preview):
                self.fail("Incomplete resolution reached approval")

            with self.subTest(cause=cause):
                self.assertEqual(integrate(self.child, verify, resolve=attempt, approve=approve).status, "blocked")
                self.unchanged()

    def test_parent_edit_while_approval_is_open_invalidates_resolution(self):
        async def approve(preview):
            (self.parent / "other").write_text("my edit")
            return True

        self.assertEqual(integrate(self.child, resolve=resolve, approve=approve).status, "waiting")
        self.unchanged()
        self.assertEqual((self.parent / "other").read_text(), "my edit")

    def test_agent_changes_after_verification_invalidate_approval(self):
        workspace = None

        async def verify(root, paths):
            nonlocal workspace
            workspace = root
            return True

        async def approve(preview):
            (workspace / "code.txt").write_text("different")
            return True

        self.assertEqual(integrate(self.child, verify, resolve=resolve, approve=approve).status, "blocked")
        self.unchanged()

    def test_parent_rename_cannot_redirect_an_edit_to_a_private_file(self):
        (self.sub / "code.txt").write_text("base\n")
        git(self.parent, "add", "app/code.txt")
        git(self.parent, "mv", "app/code.txt", "app/.env")
        git(self.parent, "commit", "-qm", "Move to a private file")
        self.assertEqual(integrate(self.child, resolve=resolve, approve=accept).status, "blocked")
        self.assertEqual((self.sub / ".env").read_text(), "base\n")
