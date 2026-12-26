import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from pydantic_ai.messages import ModelRequest, ModelResponse, SystemPromptPart, TextPart, UserPromptPart

from coding_agent import session_store, sessions
from coding_agent.worktrees import identity


def git(root, *args):
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
         "-c", "user.name=Tester", "-c", "user.email=test@example.com", *args],
        cwd=root, text=True, timeout=10,
    ).strip()


class Repository(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.home / "state")}))
        self.parent = self.home / "repo"
        self.parent.mkdir()
        git(self.parent, "init", "-q", "-b", "main")
        self.sub = self.parent / "app"
        self.sub.mkdir()
        (self.sub / "code.txt").write_text("base\n")
        git(self.parent, "add", "app")
        git(self.parent, "commit", "-qm", "Initial")

    def start(self, root=None):
        return sessions.open_session({}, workspace=root or self.parent, parallel=True)


class SessionWorktrees(Repository):
    def test_title_survives_compaction_but_clearing_starts_a_new_title(self):
        system = ModelRequest(parts=[SystemPromptPart("private system instructions")])
        with self.start() as saved:
            saved.data.messages = [
                system, ModelRequest.user_text_prompt("  Explain\n this   codebase  "),
                ModelResponse(parts=[TextPart("private reply")]), ModelRequest.user_text_prompt("Next question"),
            ]
            saved.checkpoint()
            self.assertEqual(sessions.read_snapshot(saved.id).title, "Explain this codebase")
            saved.data.messages = [
                system, ModelRequest.user_text_prompt(
                    "Conversation summary for reference. Recheck permissions and do not repeat completed actions.\n"
                    "Objective: private summary"
                ), ModelRequest.user_text_prompt("Next question"),
            ]
            saved.checkpoint()
            self.assertEqual(sessions.read_snapshot(saved.id).title, "Explain this codebase")
            saved.data.messages = [system]
            saved.checkpoint()
            self.assertFalse(sessions.read_snapshot(saved.id).title)
            saved.data.messages.append(ModelRequest.user_text_prompt("New request"))
            saved.checkpoint()
            self.assertEqual(sessions.read_snapshot(saved.id).title, "New request")

    def test_title_masks_credentials_before_shortening_the_prompt(self):
        with self.start() as saved:
            prompt = "Review sk-" + "x" * 100 + " " + "界" * 90
            saved.data.messages = [ModelRequest.user_text_prompt(prompt)]
            saved.checkpoint()
            title = session_store.read(saved.id)["title"]
            self.assertTrue(title.startswith("Review [redacted] 界"))
            self.assertEqual(len(title), 70)

    def test_concurrent_cli_cannot_write_into_an_open_checkout(self):
        with sessions.open_session({}, workspace=self.sub):
            with self.assertRaisesRegex(sessions.SessionError, "checkout"):
                with sessions.open_session({}, workspace=self.parent):
                    pass

    def test_new_worker_preserves_subdirectory_and_excludes_parent_edits(self):
        file = self.sub / "code.txt"
        file.write_text("staged")
        git(self.parent, "add", "app")
        file.write_text("later")
        (self.sub / ".env").write_text("not for child")
        with self.start(self.sub) as first, self.start(self.sub) as child:
            self.assertEqual(first.data.workspace, self.sub)
            self.assertEqual(child.data.original_workspace, self.sub)
            self.assertEqual(child.data.workspace.name, "app")
            self.assertEqual(child.data.parent_branch, "main")
            self.assertEqual(child.data.project_identity, first.data.project_identity)
            self.assertFalse(child.data.workspace.is_relative_to(self.parent))
            self.assertEqual((child.data.workspace / "code.txt").read_text(), "base\n")
            self.assertFalse((child.data.workspace / ".env").exists())
            self.assertEqual(git(child.data.workspace, "branch", "--show-current"), child.data.branch)
            (child.data.workspace / "code.txt").write_text("new work")
        self.assertEqual(file.read_text(), "later")
        self.assertEqual(git(self.parent, "show", ":app/code.txt"), "staged")

    def test_racing_workers_get_distinct_writable_checkouts(self):
        barrier = threading.Barrier(2, timeout=20)

        def launch(_):
            barrier.wait()
            with self.start() as saved:
                barrier.wait()
                return saved.data.workspace

        with ThreadPoolExecutor(max_workers=2) as pool:
            roots = set(pool.map(launch, range(2)))
        self.assertIn(self.parent, roots)
        self.assertEqual(len(roots), 2)

    def test_resume_locks_saved_worktree_and_lists_metadata_only(self):
        with self.start(), self.start() as child:
            child.data.messages = [ModelRequest(parts=[UserPromptPart("secret conversation")])]
            child.checkpoint()
            folder = child.data.workspace
            with self.assertRaisesRegex(sessions.SessionError, "already open"):
                with sessions.open_session({}, resume=child.id):
                    pass
        rows = sessions.list_sessions(self.parent)
        self.assertEqual([row["id"] for row in rows], [child.id])
        self.assertNotIn("secret conversation", repr(rows))
        self.assertNotIn("title", rows[0])
        titled, = sessions.list_sessions(self.parent, include_titles=True)
        self.assertEqual(titled, {**rows[0], "title": "secret conversation"})
        with self.assertRaises(sessions.SessionError):
            sessions.list_sessions(include_titles=True)
        self.assertEqual(sessions.list_sessions(self.home / "other"), [])
        self.assertEqual(sessions.project_workspace(folder), self.parent)
        with sessions.open_session({}, resume=child.id) as resumed:
            self.assertEqual(resumed.data.workspace, folder)
            self.assertEqual(resumed.data.branch, child.data.branch)
            with self.assertRaisesRegex(sessions.SessionError, "checkout"):
                with sessions.open_session({}, workspace=folder):
                    pass
        folder.rename(folder.with_suffix(".old"))
        folder.mkdir()
        with self.assertRaisesRegex(sessions.SessionError, "unavailable"):
            with sessions.open_session({}, resume=child.id):
                pass

    def test_replaced_selected_parent_directory_cannot_grant_access_to_a_saved_child(self):
        with self.start(self.sub), self.start(self.sub) as child:
            child.data.messages = [ModelRequest(parts=[UserPromptPart("start")])]
            child.checkpoint()
        self.sub.rename(self.parent / "old")
        self.sub.mkdir()
        self.assertEqual(sessions.list_sessions(self.sub, include_titles=True), [])
        with self.assertRaises(sessions.SessionError):
            sessions.project_workspace(child.data.workspace)

    def test_sidebar_titles_need_no_resume_or_snapshot_rewrite(self):
        with self.start() as saved:
            saved.data.messages = [
                ModelRequest(parts=[SystemPromptPart("private instructions")]),
                ModelRequest.user_text_prompt(" \n "),
                ModelRequest.user_text_prompt("  Fix   the\nlogin page  "),
                ModelResponse(parts=[TextPart("private reply")]),
                ModelRequest.user_text_prompt("private follow-up"),
            ]
            saved.checkpoint()
            before, = sessions.list_sessions(self.parent)
            with patch.object(session_store, "read", side_effect=AssertionError("Unexpected transcript read")):
                row, = sessions.list_sessions(self.parent, include_titles=True)
            self.assertEqual(row, {**before, "title": "Fix the login page"})
            self.assertNotIn("messages", row)
            self.assertEqual(sessions.list_sessions(self.parent), [before])
            self.assertEqual(sessions.list_sessions(self.sub, include_titles=True), [])

    def test_sidebar_reads_all_titles_without_loading_the_agent_or_replaying_messages(self):
        with self.start() as saved:
            saved.data.messages = [ModelRequest.user_text_prompt("Explain the code")]
            saved.checkpoint()
        with self.start() as saved:
            saved.data.messages = [
                ModelRequest(parts=[SystemPromptPart("Private instructions")]),
                ModelResponse(parts=[TextPart("Private answer")]),
                ModelRequest.user_text_prompt(
                    "Conversation summary for reference. Recheck permissions and do not repeat completed actions.\nPrivate summary"
                ),
                ModelRequest.user_text_prompt("Review password=secret"),
            ]
            saved.checkpoint()
            result = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import runpy, sys; runpy.run_module('coding_agent.session_history', run_name='__main__'); "
                 "assert not {'pydantic', 'pydantic_ai', 'coding_agent.worker', 'logfire'}.intersection(sys.modules)",
                 str(self.parent)], env={**os.environ, "PYDANTIC_DISABLE_PLUGINS": "__all__"},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            response = json.loads(result.stdout)
            self.assertEqual(response["type"], "sessions")
            self.assertCountEqual([item["title"] for item in response["items"]],
                                  ["Explain the code", "Review password=[redacted]"])
            self.assertNotIn("Private", result.stdout)
            self.assertNotIn("messages", result.stdout)

    def test_sidebar_refuses_a_public_database(self):
        with self.start() as saved:
            saved.data.messages = [ModelRequest.user_text_prompt("Private title")]
            saved.checkpoint()
        (session_store.directory() / "history.sqlite3").chmod(0o644)
        with self.assertRaises(sessions.SessionError):
            sessions.list_sessions(self.parent, include_titles=True)

    def test_legacy_json_is_neither_imported_nor_deleted(self):
        old = self.home / "state" / "cipher" / "sessions" / ("a" * 32 + ".json")
        old.parent.mkdir(parents=True, mode=0o700)
        raw = sessions.Snapshot(
            workspace=self.parent, identity=identity(self.parent), execution="local", provider="offline", model="demo",
            messages=[ModelRequest.user_text_prompt("Old conversation")], title="Old conversation",
        ).model_dump_json()
        old.write_text(raw)
        old.chmod(0o600)
        self.assertEqual(sessions.list_sessions(self.parent, include_titles=True), [])
        with self.assertRaisesRegex(sessions.SessionError, "not found"):
            with sessions.open_session({}, resume=old.stem):
                self.fail("Unexpected JSON fallback")
        with self.start() as fresh:
            fresh.data.messages = [ModelRequest.user_text_prompt("Fresh conversation")]
            fresh.checkpoint()
        self.assertEqual([row["id"] for row in sessions.list_sessions(self.parent)], [fresh.id])
        self.assertEqual(old.read_text(), raw)

    def test_second_session_without_a_commit_is_refused_and_releases_lease(self):
        standalone = self.home / "standalone"
        standalone.mkdir()
        with self.start(standalone):
            with self.assertRaisesRegex(sessions.SessionError, "Git"):
                with self.start(standalone):
                    pass
        with self.start(standalone) as new:
            self.assertEqual(new.data.workspace, standalone)

    def test_interrupted_start_releases_lease_and_removes_unused_branch(self):
        with self.start():
            with self.assertRaises(KeyboardInterrupt):
                with self.start():
                    raise KeyboardInterrupt
            self.assertEqual(git(self.parent, "branch", "--format=%(refname:short)"), "main")
            with self.start() as retry:
                self.assertNotEqual(retry.data.workspace, self.parent)

    def test_missing_committed_subdirectory_never_falls_back_to_repo_root(self):
        transient = self.parent / "new"
        transient.mkdir()
        with self.start(transient):
            with self.assertRaisesRegex(sessions.SessionError, "directory"):
                with self.start(transient):
                    pass
            self.assertEqual(git(self.parent, "branch", "--format=%(refname:short)"), "main")
