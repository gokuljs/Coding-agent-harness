from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from coding_agent.memory import ProjectMemory


class MemoryReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.parent / "project"
        self.root.mkdir()
        self.directory = self.root / ".cipher" / "memory"
        self.index = self.directory / "MEMORY.md"
        self.memory = ProjectMemory(self.root, 2000, len)

    async def queue(self, **facts: str) -> None:
        items = [{"topic": "commands", "key": key, "text": text} for key, text in facts.items()]
        await self.memory.extract("test", AsyncMock(return_value=json.dumps(items)))

    async def test_reject_or_pause_before_any_write(self) -> None:
        await self.queue(build="make build", test="make test")
        decide = AsyncMock(side_effect=["denied", "cancelled"])
        self.assertFalse(await self.memory.review(decide))
        self.assertEqual(self.memory.pending_count, 1)
        self.assertNotIn("make test", self.memory.last_review)
        for decision in ("steered", "expired"):
            self.assertFalse(await self.memory.review(AsyncMock(return_value=decision)))
            self.assertEqual(self.memory.pending_count, 1)
        self.assertFalse((self.root / ".cipher").exists())
        decide = AsyncMock(return_value="approved")
        self.assertTrue(await self.memory.review(decide))
        self.assertEqual(self.memory.pending_count, 0)
        action, preview = decide.await_args.args
        self.assertEqual(action, "save_memory")
        self.assertIn(".cipher/memory/MEMORY.md", preview)
        self.assertIn("+" + self.index.read_text(), preview)
        self.assertNotIn("make build", self.index.read_text())
        self.assertEqual([self.index], list(self.directory.iterdir()))
        self.assertEqual(self.memory.index(), self.index.read_text())

    async def test_corrects_existing_fact_and_ignores_saved_duplicates(self) -> None:
        self.directory.mkdir(parents=True)
        self.index.write_text("# My notes\nDo not replace this.")
        await self.queue(test="make test")
        self.assertTrue(await self.memory.review(AsyncMock(return_value="approved")))
        await self.queue(test="make test", another="make test")
        self.assertEqual(self.memory.pending_count, 0)
        await self.queue(test="uv run pytest")
        decide = AsyncMock(return_value="approved")
        self.assertTrue(await self.memory.review(decide))
        self.assertIn("make test", decide.await_args.args[1])
        self.assertNotIn("make test", self.memory.index())
        self.assertEqual(self.memory.index().count("uv run pytest"), 1)
        self.assertTrue(self.memory.index().startswith("# My notes\nDo not replace this.\n"))

    async def test_stale_preview_requires_fresh_approval(self) -> None:
        await self.queue(test="make test")
        calls = []

        async def decide(action: str, details: str) -> str:
            calls.append((action, details))
            if len(calls) == 1:
                self.directory.mkdir(parents=True)
                self.index.write_text("Concurrent edit\n")
            return "approved" if len(calls) < 3 else "cancelled"

        self.assertFalse(await self.memory.review(decide))
        self.assertEqual([name for name, _ in calls], ["save_memory", "retry_save", "save_memory"])
        self.assertNotEqual(calls[0][1], calls[2][1])
        self.assertNotIn("make test", calls[1][1])
        self.assertEqual(self.index.read_text(), "Concurrent edit\n")
        self.assertEqual(self.memory.pending_count, 1)
        self.assertTrue(await self.memory.review(AsyncMock(return_value="approved")))
        self.assertIn("Concurrent edit\n", self.index.read_text())
        self.assertIn("make test", self.index.read_text())

    async def test_preview_omits_unrelated_private_lines_and_discard_cancels_the_write(self) -> None:
        self.directory.mkdir(parents=True)
        original = "password=private-fake-credential\n"
        self.index.write_text(original)
        await self.queue(test="make test")

        async def discard(action: str, details: str) -> str:
            self.assertEqual(action, "save_memory")
            self.assertIn("make test", details)
            self.assertNotIn("private-fake-credential", details)
            self.memory.discard()
            return "approved"

        await self.memory.review(discard)
        self.assertEqual(self.index.read_text(), original)
        self.assertNotIn("private-fake-credential", self.memory.inspect())

    async def test_failed_topic_write_rolls_back_and_retry_only_reviews_unsaved_item(self) -> None:
        detail = "Run make verify with these arguments " + "--check " * 40
        await self.queue(build="make build", outdated="old command", verify=detail)
        replace = os.replace

        def fail_topic(source, target, **kwargs):
            if target == "commands.md":
                raise OSError("private-failure-details")
            return replace(source, target, **kwargs)

        decide = AsyncMock(side_effect=["approved", "denied", "approved", "cancelled"])
        with patch("coding_agent.microvm_patch.os.replace", side_effect=fail_topic):
            self.assertFalse(await self.memory.review(decide))
        self.assertEqual(decide.await_args.args[0], "retry_save")
        details = decide.await_args.args[1]
        self.assertIn("Saved commands / build", details)
        self.assertIn("Discarded commands / outdated", details)
        self.assertIn("Could not save commands / verify", details)
        self.assertNotIn("private-failure-details", details)
        self.assertNotIn(detail.strip(), details)
        self.assertEqual(self.memory.pending_count, 1)
        self.assertIn("make build", self.index.read_text())
        self.assertNotIn("commands.md", self.index.read_text())
        self.assertFalse((self.directory / "commands.md").exists())
        retry = AsyncMock(return_value="approved")
        self.assertTrue(await self.memory.review(retry))
        retry.assert_awaited_once()
        self.assertIn("commands.md", self.memory.index())
        self.assertIn(detail.strip(), self.memory.read_topic("commands"))
        self.assertNotIn(detail.strip(), self.memory.index())
        self.assertEqual(self.index.read_text().count("make build"), 1)

    async def test_refuses_symlinks_and_replaced_project_even_after_approval(self) -> None:
        await self.queue(test="make test")

        async def replace_project(action: str, details: str) -> str:
            if action == "save_memory":
                self.root.rename(self.parent / "old")
                self.root.mkdir()
                return "approved"
            return "cancelled"

        self.assertFalse(await self.memory.review(replace_project))
        self.assertFalse(self.index.exists())
        self.root.rmdir()
        (self.parent / "old").rename(self.root)
        (self.root / ".cipher").symlink_to(self.parent)
        decide = AsyncMock(return_value="denied")
        self.assertTrue(await self.memory.review(decide))
        self.assertEqual(decide.await_args.args[0], "retry_save")
        self.assertEqual(self.memory.pending_count, 0)
        self.assertFalse((self.parent / "memory").exists())
