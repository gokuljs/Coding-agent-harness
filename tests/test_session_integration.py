import asyncio
from unittest.mock import patch

from pydantic_ai.messages import ModelRequest, UserPromptPart

from coding_agent import sessions
from coding_agent.microvm_patch import _diff_entries
from coding_agent.microvm_workspace import FileEntry
from tests.test_session_worktrees import Repository, git


async def passes(root, paths):
    return True


def publish(saved, path, content, *, verified=True):
    target = saved.data.workspace / path
    before = {path: FileEntry("file", 0o644, target.read_bytes())} if target.exists() else {}
    after = {path: FileEntry("file", 0o644, content.encode())} if content is not None else {}
    change = _diff_entries(before, after, context=3)
    change.apply(saved.data.workspace)
    saved.record_publication(change._changes, verified=verified)
    saved.data.messages = [ModelRequest(parts=[UserPromptPart("start")])]
    saved.checkpoint()


def integrate(child, verify=passes, **kwargs):
    from coding_agent.integration import integrate as run
    return asyncio.run(run(child, verify, **kwargs))


class Integration(Repository):
    def setUp(self):
        super().setUp()
        self.main = self.enterContext(self.start())
        self.main.set_busy(False)

    def child(self):
        return self.enterContext(self.start())

    def test_busy_and_dirty_parent_wait_then_merge_into_latest_clean_commit(self):
        child = self.child()
        publish(child, "app/code.txt", "new\n")
        self.main.set_busy(True)
        self.assertEqual(integrate(child).status, "waiting")
        self.main.set_busy(False)
        extra = self.parent / "other"
        extra.write_text("edited")
        self.assertEqual(integrate(child).status, "waiting")
        git(self.parent, "add", "other")
        self.assertEqual(integrate(child).status, "waiting")
        self.assertEqual(git(self.parent, "show", ":other"), "edited")
        git(self.parent, "commit", "-qm", "Parent advances")
        verified = []

        async def verify(root, paths):
            self.assertNotIn(root, (self.parent, child.data.workspace))
            verified.append((paths, (root / "other").read_text(), (root / "app/code.txt").read_text()))
            return True

        result = integrate(child, verify)
        self.assertEqual(result.status, "integrated", result.message)
        self.assertEqual(verified, [(["app/code.txt"], "edited", "new\n")])
        self.assertEqual((self.sub / "code.txt").read_text(), "new\n")
        self.assertEqual(git(self.parent, "status", "--porcelain"), "")
        self.assertEqual(git(child.data.workspace, "status", "--porcelain"), "")
        self.assertEqual(child.data.integrated_commit, git(child.data.workspace, "rev-parse", "HEAD"))
        self.assertEqual(integrate(child).status, "unchanged")

    def test_resumed_worktree_only_integrates_new_publications(self):
        with self.start(self.sub) as child:
            publish(child, "code.txt", "first\n")
            self.assertEqual(integrate(child).status, "integrated")
        with sessions.open_session({}, resume=child.id) as resumed:
            publish(resumed, "code.txt", "second\n")
            self.assertEqual(integrate(resumed).status, "integrated")
        self.assertEqual((self.sub / "code.txt").read_text(), "second\n")
        self.assertEqual(git(self.parent, "rev-list", "--count", "HEAD"), "3")

    def test_creation_and_deletion_keep_literal_pathnames(self):
        child = self.child()
        publish(child, "app/code.txt", None)
        publish(child, "app/[test].txt", "brackets")
        publish(child, "app/code with spaces.txt", "spaces")
        result = integrate(child)
        self.assertEqual(result.status, "integrated", result.message)
        self.assertFalse((self.sub / "code.txt").exists())
        self.assertEqual((self.sub / "[test].txt").read_text(), "brackets")
        self.assertEqual((self.sub / "code with spaces.txt").read_text(), "spaces")

    def test_rewritten_parent_never_reintroduces_already_integrated_edits(self):
        child = self.child()
        publish(child, "old.md", "initial")
        self.assertEqual(integrate(child).status, "integrated")
        git(self.parent, "switch", "-qc", "previous")
        git(self.parent, "branch", "-f", "main", child.data.base_commit)
        git(self.parent, "switch", "-q", "main")
        publish(child, "new.md", "new")
        self.assertEqual(integrate(child).status, "blocked")
        self.assertFalse((self.parent / "old.md").exists())

    def test_unverified_edited_and_unattributed_files_never_merge(self):
        for cause in ("unverified", "other", "earlier", "later", "staged", "replaced"):
            with self.subTest(cause=cause):
                child = self.child()
                target = child.data.workspace / "app/code.txt"
                if cause == "earlier":
                    target.write_text("someone else")
                publish(child, "app/code.txt", "new", verified=cause != "unverified")
                if cause == "later":
                    target.write_text("changed later")
                elif cause == "replaced":
                    target.write_text("outside")
                    publish(child, "app/code.txt", "edited again")
                elif cause == "other":
                    (child.data.workspace / "other").write_text("unattributed")
                elif cause == "staged":
                    git(child.data.workspace, "add", "app")
                self.assertEqual(integrate(child).status, "blocked")
                self.assertEqual((self.sub / "code.txt").read_text(), "base\n")
                self.assertEqual(git(child.data.workspace, "rev-list", "--count", "HEAD"), "1")

    def test_failed_or_stale_verification_cannot_publish(self):
        for cause in ("failure", "child", "checked", "parent", "index", "branch"):
            with self.subTest(cause=cause):
                child = self.child()
                publish(child, "app/code.txt", "new\n")

                async def verify(root, paths):
                    if cause == "child":
                        (child.data.workspace / "app/code.txt").write_text("external")
                    elif cause == "checked":
                        (root / "app/code.txt").write_text("untested")
                    elif cause == "parent":
                        git(self.parent, "commit", "--allow-empty", "-qm", "Moved")
                    elif cause == "index":
                        (self.parent / "outside").write_text("staged")
                        git(self.parent, "add", "outside")
                    elif cause == "branch":
                        git(self.parent, "switch", "-qc", "switched")
                    return cause != "failure"

                self.assertIn(integrate(child, verify).status, ("blocked", "waiting"))
                self.assertEqual((self.sub / "code.txt").read_text(), "base\n")
                if cause == "index":
                    self.assertEqual(git(self.parent, "show", ":outside"), "staged")
                    git(self.parent, "commit", "-qm", "Keep staged edit")

    def test_ignored_parent_collision_is_preserved(self):
        (self.parent / ".git/info/exclude").write_text("local.txt\n")
        (self.parent / "local.txt").write_text("private")
        child = self.child()
        publish(child, "local.txt", "generated")
        self.assertNotEqual(integrate(child).status, "integrated")
        self.assertEqual((self.parent / "local.txt").read_text(), "private")

    def test_two_children_serialize_and_second_rechecks_combined_files(self):
        first, second = self.child(), self.child()
        publish(first, "first", "one")
        publish(second, "second", "two")
        observed = []

        async def check_first(root, paths):
            from coding_agent.integration import integrate
            observed.append((await integrate(second, passes)).status)
            return True

        async def check_second(root, paths):
            observed.append((root / "first").read_text())
            return False

        self.assertEqual(integrate(first, check_first).status, "integrated")
        self.assertEqual(integrate(second, check_second).status, "blocked")
        self.assertEqual(observed, ["waiting", "one"])
        self.assertFalse((self.parent / "second").exists())
        self.assertEqual(integrate(second).status, "integrated")
        self.assertEqual((self.parent / "second").read_text(), "two")

    def test_resume_reconciles_an_interrupted_publication(self):
        with self.start() as child:
            publish(child, "new.md", "integrated")
            with patch("coding_agent.integration._finish", side_effect=OSError):
                self.assertEqual(integrate(child).status, "blocked")
            tip = git(self.parent, "rev-parse", "HEAD")
            self.assertEqual((self.parent / "new.md").read_text(), "integrated")
        with sessions.open_session({}, resume=child.id) as resumed:
            self.assertEqual(integrate(resumed).status, "integrated")
            self.assertEqual(git(self.parent, "rev-parse", "HEAD"), tip)
            self.assertEqual(git(resumed.data.workspace, "status", "--porcelain"), "")
            self.assertFalse(resumed.data.publications)
