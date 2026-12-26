import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from coding_agent import session_store as store
from coding_agent.worktrees import SessionError, identity


class SessionStoreTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
        }))
        self.project = self.home / "project"
        self.project.mkdir()

    def snapshot(self, title, folder=None):
        folder = folder or self.project
        return {
            "workspace": str(folder), "identity": list(identity(folder)), "title": title,
            "provider": "self-hosted", "execution": "local", "model": "offline", "integration": "primary",
            "messages": [{"role": "user", "text": title}], "checks": [{"result": "passed"}],
            "extra": {"nested": [1, None, "λ"]},
        }

    def test_invalid_json_preserves_previous_snapshot_and_summary(self):
        key = "a" * 32
        with self.assertRaises(FileNotFoundError):
            store.read(key)
        previous = self.snapshot("Original")
        store.save(key, previous)
        before = store.summaries(self.project, include_titles=True)
        invalid = self.snapshot("Replacement")
        invalid["messages"].append({"cost": float("nan")})
        with self.assertRaises(ValueError):
            store.save(key, invalid)
        self.assertEqual(store.read(key), previous)
        self.assertEqual(store.summaries(self.project, include_titles=True), before)

    def test_concurrent_first_saves_keep_every_session(self):
        snapshots = {f"{i:032x}": self.snapshot(f"Task {i}") for i in range(1, 9)}
        start = Barrier(len(snapshots))

        def save(key):
            start.wait(timeout=5)
            store.save(key, snapshots[key])

        with ThreadPoolExecutor(max_workers=len(snapshots)) as pool:
            list(pool.map(save, snapshots))
        self.assertCountEqual([row["id"] for row in store.summaries(None)], snapshots)
        for key, expected in snapshots.items():
            self.assertEqual(store.read(key), expected)

    def test_session_lock_rejects_only_a_second_owner_and_releases_on_exit(self):
        key = "a" * 32
        with store.session_lock(key), store.session_lock("b" * 32):
            with self.assertRaises(SessionError):
                with store.session_lock(key):
                    self.fail("Two workers acquired the same session")
        with store.session_lock(key):
            store.save(key, self.snapshot("Resumed"))

    def test_pages_are_scoped_to_the_folder_and_sorted_by_last_save(self):
        other = self.home / "other"
        other.mkdir()
        a, b, c, d = (letter * 32 for letter in "abcd")
        store.save(a, self.snapshot("First"))
        store.save(b, self.snapshot("Second"))
        store.save(c, self.snapshot("Third"))
        store.save(d, self.snapshot("Unrelated", other))
        store.save(a, self.snapshot("Updated"))
        page = store.summaries(self.project, include_titles=True, limit=2)
        page += store.summaries(self.project, include_titles=True, limit=2, offset=2)
        self.assertEqual([(row["id"], row["title"]) for row in page],
                         [(a, "Updated"), (c, "Third"), (b, "Second")])
        timestamps = [row["updated_at"] for row in page]
        self.assertEqual(timestamps, sorted(timestamps, reverse=True))
        for row in store.summaries(None):
            self.assertTrue({"title", "messages", "checks", "extra"}.isdisjoint(row))

    def test_replaced_folder_cannot_list_previous_or_linked_chat_titles(self):
        child = self.home / "private"
        child.mkdir()
        store.save("a" * 32, self.snapshot("Original"))
        linked = self.snapshot("Linked", child)
        linked.update(original_workspace=str(self.project), original_workspace_identity=list(identity(self.project)))
        store.save("b" * 32, linked)
        rows = store.summaries(self.project, include_titles=True)
        self.assertCountEqual([row["title"] for row in rows], ["Original", "Linked"])
        self.project.rename(self.home / "moved")
        self.project.mkdir()
        self.assertEqual(store.summaries(self.project, include_titles=True), [])
        store.save("c" * 32, self.snapshot("New project"))
        rows = store.summaries(self.project, include_titles=True)
        self.assertEqual([row["title"] for row in rows], ["New project"])

    def test_failed_second_write_rolls_back_both_tables(self):
        import sqlite3

        key = "e" * 32
        original = self.snapshot("First")
        store.save(key, original)
        with store.connect() as db:
            db.execute("""CREATE TRIGGER fail_summary BEFORE INSERT ON chats
                          BEGIN SELECT RAISE(ABORT, 'test interrupted write'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            store.save(key, self.snapshot("Never committed"))
        self.assertEqual(store.read(key), original)
        path = store.directory() / "history.sqlite3"
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        path.chmod(0o644)
        with self.assertRaises(SessionError):
            store.read(key)

    def test_listing_does_not_scan_or_open_legacy_snapshots(self):
        legacy = self.home / "state/cipher/sessions"
        legacy.mkdir(parents=True, mode=0o700)
        for i in range(1000):
            with (legacy / f"{i:032x}.json").open("wb") as stream:
                stream.truncate(128 * 1024)
        store.save("a" * 32, self.snapshot("New chat"))
        original = os.open

        def checked_open(name, *args, **kwargs):
            self.assertNotIn(str(legacy), str(name))
            return original(name, *args, **kwargs)

        with patch("os.open", side_effect=checked_open), patch("os.scandir", side_effect=AssertionError), \
                patch("pathlib.Path.open", side_effect=AssertionError):
            rows = store.summaries(self.project, include_titles=True, limit=64)
        self.assertEqual([row["title"] for row in rows], ["New chat"])
