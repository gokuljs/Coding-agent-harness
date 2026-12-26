import fcntl
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from coding_agent import reset, session_store, settings


class ResetTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "XDG_STATE_HOME": str(home / "state"),
            "XDG_CONFIG_HOME": str(home / "config"), "CIPHER_RECORDINGS_DIR": str(home / "custom"),
        }, clear=True))
        self.enterContext(patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir=str(home))))
        self.workspace = home / "project"
        self.workspace.mkdir()
        self.enterContext(patch.object(settings, "CHECKOUT", self.workspace))
        self.state = home / "state/cipher"
        self.config = settings.config_dir(self.workspace)
        self.store = session_store.directory(self.workspace)
        self.trust = home / ".local/state/cipher/trust"
        self.key = "a" * 32
        self.legacy = self.state / "sessions" / f"{self.key}.json"
        self.database = self.store / "history.sqlite3"
        with session_store.connect() as db:
            db.execute("CREATE TABLE pending (session_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("INSERT INTO pending VALUES (?, ?)", (self.key, "private pending content"))
        settings.save_profile({"provider": "openai"}, credential=("openai", "private key"), workspace=self.workspace)
        self.file(self.legacy)

    def file(self, path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600)
        path.write_text("keep safe")
        return path

    def test_warning_then_full_reset_removes_only_managed_files(self):
        warning = reset.reset_warning(self.workspace)
        self.assertIn("1", warning)
        self.assertIn("pending", warning.lower())
        self.assertNotIn("private", warning)
        self.assertTrue(self.database.exists())
        grant = "b" * 64
        removed = [self.file(p) for p in [
            self.legacy.with_suffix(".lock"), self.store / f"{self.key}.lock", self.store / "publish-1-2.lock",
            self.state / "recordings" / f"{self.key}.json", self.state / "recordings" / f"{self.key}.partial",
            self.trust / grant / grant, self.config / f"uploads-{grant}.json", self.config / f"uploads-{grant}.lock",
            *(self.store / f"history.sqlite3-{suffix}" for suffix in ("wal", "shm", "journal")),
        ]]
        kept = [self.file(p) for p in [
            self.state / "sessions/notes.json", self.state / "recordings/personal.json",
            self.legacy.parent / f"worktree-{self.key}/.git", self.store / f"worktree-{self.key}/uncommitted",
            self.workspace / ".git/refs/heads/work", self.workspace / ".cipher/memory/notes.md",
            self.config / "terraform-example/terraform.tfstate", self.config / "registries.toml",
            self.config / "roles/reviewer.toml", Path.home() / ".cipher/skills/a/SKILL.md",
            Path.home() / "custom" / f"{self.key}.json", Path.home() / ".aws/credentials",
        ]]
        reset.reset_all(self.workspace)
        reset.reset_all(self.workspace)
        self.assertFalse(any(p.exists() for p in [*removed, self.database, self.legacy, self.config / "settings.json"]))
        self.assertTrue(all(p.read_text() == "keep safe" for p in kept))
        self.assertEqual(session_store.summaries(), [])

    def test_reset_protects_shared_settings_and_grants_across_state_roots(self):
        other = Path.home() / "other"
        with session_store.session_lock(self.key), patch.dict(os.environ, XDG_STATE_HOME=str(other)):
            with self.assertRaisesRegex(ValueError, "session"):
                reset.reset_all(self.workspace)
        grant = self.file(self.trust / ("b" * 64) / ("c" * 64))
        with session_store.session_lock(self.key), patch.dict(os.environ, XDG_STATE_HOME=str(other),
                                                              XDG_CONFIG_HOME=str(other / "config")):
            with self.assertRaisesRegex(ValueError, "session"):
                reset.reset_all(self.workspace)
        self.assertTrue(grant.exists())
        self.assertTrue(settings.read_profile(self.workspace))

    def test_alternate_home_cannot_clear_account_verification_grants(self):
        grant = self.file(self.trust / ("b" * 64) / ("c" * 64))
        with patch.dict(os.environ, HOME=str(Path.home() / "other")):
            self.assertIn("alternate HOME", reset.reset_warning(self.workspace))
            reset.reset_all(self.workspace)
        self.assertTrue(grant.exists())
        self.assertFalse(self.database.exists())

    def test_legacy_only_preserves_current_history_profile_and_worktree(self):
        linked = self.file(self.legacy.parent / f"worktree-{self.key}/app")
        reset.clean_legacy(self.workspace)
        self.assertFalse(self.legacy.exists())
        self.assertTrue(linked.exists())
        self.assertTrue(self.database.exists())
        self.assertTrue(settings.read_profile(self.workspace))

    def test_preview_without_a_database_does_not_create_one(self):
        with patch.dict(os.environ, XDG_STATE_HOME=str(Path.home() / "fresh")):
            self.assertIn("0 chats", reset.reset_warning(self.workspace))
        self.assertFalse((Path.home() / "fresh").exists())

    def test_rejects_storage_inside_the_selected_project(self):
        config = self.workspace / "cipher"
        config.mkdir(mode=0o700)
        with patch.dict(os.environ, XDG_CONFIG_HOME=str(self.workspace)):
            with self.assertRaises(ValueError):
                reset.reset_all(self.workspace)
        self.assertEqual(list(config.iterdir()), [])
        path = self.file(self.workspace / "cipher/sessions" / self.legacy.name)
        with patch.dict(os.environ, XDG_STATE_HOME=str(self.workspace)):
            for operation in (reset.reset_all, reset.clean_legacy):
                with self.assertRaises(ValueError):
                    operation(self.workspace)
        self.assertEqual(path.read_text(), "keep safe")
        self.assertTrue(settings.read_profile(self.workspace))

    def test_writer_or_locked_legacy_chat_blocks_both_resets_before_deletion(self):
        for operation in (reset.reset_all, reset.clean_legacy):
            with session_store.session_lock(self.key), self.assertRaises(ValueError):
                operation(self.workspace)
            with self.legacy.with_suffix(".lock").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaises(ValueError):
                    operation(self.workspace)
        self.assertTrue(self.legacy.exists())
        self.assertTrue(self.database.exists())
        self.assertTrue(settings.read_profile(self.workspace))

    def test_unsafe_recordings_folder_or_hardlink_aborts_before_any_removal(self):
        recordings = self.state / "recordings"
        target = self.file(self.workspace / f"{self.key}.json")
        recordings.symlink_to(self.workspace)
        with self.assertRaises(ValueError):
            reset.reset_all(self.workspace)
        recordings.unlink()
        recordings.mkdir(mode=0o700)
        (recordings / target.name).hardlink_to(target)
        with self.assertRaises(ValueError):
            reset.reset_all(self.workspace)
        self.assertEqual(target.read_text(), "keep safe")
        self.assertTrue(self.database.exists())
        self.assertTrue(self.legacy.exists())
        self.assertTrue(settings.read_profile(self.workspace))
