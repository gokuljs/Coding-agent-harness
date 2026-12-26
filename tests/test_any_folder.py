"""Independent conversations must keep the exact directory the user selected."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart

from coding_agent import cli, run, worker
from coding_agent.sessions import SessionError, open_session, read_snapshot
from coding_agent.workspace_identity import identity
from tests.test_session_worktrees import Repository, git


class AnyFolder(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.home / "empty folder"
        self.folder.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "CIPHER_SOCRATICODE_ROOT": "",
        }))

    def test_empty_folder_allows_concurrent_chats_but_only_one_owner_per_id(self):
        with patch("subprocess.Popen", side_effect=AssertionError("Opening a chat ran a subprocess")):
            with open_session({}, workspace=self.folder, isolated=True) as first:
                with open_session({}, workspace=self.folder, isolated=True) as second:
                    self.assertNotEqual(first.id, second.id)
                    second.data.messages = [ModelRequest.user_text_prompt("Remember the empty folder")]
                    second.checkpoint()
                with open_session({}, resume=second.id, isolated=True) as resumed:
                    self.assertEqual(resumed.data.workspace, self.folder)
                    self.assertEqual(resumed.data.identity, identity(self.folder))
                    with self.assertRaisesRegex(SessionError, "already open"):
                        with open_session({}, resume=second.id, isolated=True):
                            self.fail("A second worker opened the same conversation")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_cli_can_start_and_resume_while_the_tui_has_the_same_folder_open(self):
        settings = {"CODING_AGENT_PROVIDER": "openai", "CODING_AGENT_MODEL": "test"}
        model = SimpleNamespace(request=AsyncMock(return_value=ModelResponse([TextPart("Done")])))
        self.enterContext(patch.object(cli, "load_settings", side_effect=settings.copy))
        self.enterContext(patch.object(worker, "load_settings", side_effect=settings.copy))
        self.enterContext(patch.object(run, "configured_model", return_value=model))
        interactive = self.enterContext(patch.object(worker, "open_session", wraps=open_session))
        unattended = self.enterContext(patch.object(run, "open_session", wraps=open_session))

        def invoke(prompt, *options):
            with redirect_stdout(io.StringIO()) as output:
                code = cli.main(["run", prompt, "--output", "json", *options])
            self.assertEqual(code, 0, output.getvalue())
            result = json.loads(output.getvalue())
            self.assertTrue(result["session_saved"])
            return result["session_id"]

        def start_interactive(_, saved):
            self.assertEqual(saved.data.workspace, self.folder)
            saved.set_busy(True)
            key = invoke("Start", "--workspace", str(self.folder))
            self.assertNotEqual(key, saved.id)
            self.assertEqual(invoke("Continue", "--resume", key), key)
            self.assertEqual(read_snapshot(key).workspace, self.folder)
            return 0

        with patch.object(worker, "_start_interactive", side_effect=start_interactive), redirect_stderr(io.StringIO()):
            self.assertEqual(worker.main(["--workspace", str(self.folder)]), 0)
        self.assertEqual(model.request.await_count, 2)
        self.assertTrue(interactive.call_args.kwargs["isolated"])
        self.assertEqual([call.kwargs["isolated"] for call in unattended.call_args_list], [True, True])

    def test_unborn_branch_with_staged_files_needs_no_initial_commit(self):
        git(self.folder, "init", "-q", "-b", "main")
        (self.folder / "draft").write_text("staged")
        git(self.folder, "add", "draft")
        index = self.folder / ".git/index"
        before = index.read_bytes()
        with open_session({}, workspace=self.folder, isolated=True), \
                open_session({}, workspace=self.folder, isolated=True) as second:
            self.assertEqual(second.data.workspace, self.folder)
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(git(self.folder, "for-each-ref"), "")


class AnyRepositoryFolder(Repository):
    def check_folder(self, folder):
        admin = Path(git(self.parent, "rev-parse", "--absolute-git-dir"))
        before = (admin / "index").read_bytes()
        refs = git(self.parent, "for-each-ref")
        trees = git(self.parent, "worktree", "list", "--porcelain")
        with self.start(), patch("subprocess.Popen", side_effect=AssertionError("Unexpected Git lookup")):
            with open_session({}, workspace=folder, isolated=True) as first, \
                    open_session({}, workspace=folder, isolated=True) as second:
                self.assertNotEqual(first.id, second.id)
                for chat in (first, second):
                    self.assertEqual(chat.data.workspace, folder)
                    self.assertEqual(chat.data.identity, identity(folder))
        self.assertEqual((admin / "index").read_bytes(), before)
        self.assertEqual(git(self.parent, "for-each-ref"), refs)
        self.assertEqual(git(self.parent, "worktree", "list", "--porcelain"), trees)

    def test_untracked_folder_in_a_busy_parent_keeps_staged_and_unstaged_edits(self):
        code = self.sub / "code.txt"
        code.write_text("staged")
        git(self.parent, "add", "app")
        code.write_text("unstaged")
        folder = self.parent / "exp"
        folder.mkdir()
        (folder / "game.js").write_text("untracked")
        self.check_folder(folder)
        self.assertEqual(code.read_text(), "unstaged")
        self.assertEqual((folder / "game.js").read_text(), "untracked")

    def test_linked_worktree_keeps_its_own_selected_subfolder(self):
        linked = self.home / "linked"
        git(self.parent, "worktree", "add", "-q", "-b", "existing", str(linked))
        admin = Path(git(linked, "rev-parse", "--absolute-git-dir"))
        before = (admin / "index").read_bytes()
        self.check_folder(linked / "app")
        self.assertEqual((admin / "index").read_bytes(), before)
