from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coding_agent.memory import ProjectMemory


class MemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.parent / "project"
        self.root.mkdir()
        self.directory = self.root / ".cipher" / "memory"
        self.index = self.directory / "MEMORY.md"
        self.memory = ProjectMemory(self.root, token_budget=128, count_tokens=len)

    def test_uses_only_the_selected_project_and_creates_nothing_on_read(self) -> None:
        (self.parent / "AGENTS.md").write_text("outside")
        (self.parent / ".cipher" / "memory").mkdir(parents=True)
        (self.parent / ".cipher" / "memory" / "MEMORY.md").write_text("outside")
        self.assertEqual(self.memory.instructions(), "")
        self.assertEqual(self.memory.index(), "")
        self.assertIn("No saved", self.memory.inspect())
        self.assertEqual(list(self.root.iterdir()), [])
        (self.root / "AGENTS.md").write_text("inside")
        self.assertEqual(self.memory.instructions(), "inside")

    def test_model_budget_and_full_index_lookup(self) -> None:
        self.directory.mkdir(parents=True)
        self.index.write_text("a" * 4000)
        self.assertEqual(self.memory.index(), "a" * 128)
        self.assertEqual(ProjectMemory(self.root, 3000, len).index(), "a" * 2000)
        self.assertEqual(self.memory.read_topic("MEMORY.md"), "a" * 4000)
        self.assertEqual(self.index.read_text(), "a" * 4000)

    def test_byte_and_line_limits_apply_before_token_budget(self) -> None:
        self.directory.mkdir(parents=True)
        memory = ProjectMemory(self.root, 2000, lambda _: 1)
        self.index.write_text("x\n" * 210)
        self.assertEqual(memory.index(), "x\n" * 200)
        self.index.write_text("界" * 10000)
        self.assertEqual(memory.index(), "界" * (25_000 // 3))

    def test_redaction_never_brings_later_lines_or_bytes_into_the_first_request(self) -> None:
        self.directory.mkdir(parents=True)
        self.index.write_text("password=" + "x" * 25_100 + "\nout of bounds")
        self.assertNotIn("out of bounds", self.memory.index())
        self.index.write_text("-----BEGIN PRIVATE KEY-----\n" + "a\n" * 200
                              + "-----END PRIVATE KEY-----\nout of bounds")
        self.assertNotIn("out of bounds", self.memory.index())
        self.index.write_text("[" * 22_000)
        self.assertEqual(self.memory.index(), "")

    def test_startup_reads_the_prefix_even_when_the_complete_index_is_too_large(self) -> None:
        self.directory.mkdir(parents=True)
        self.index.write_text("start\n" + "a" * (2 * 1024 * 1024))
        self.assertTrue(self.memory.index().startswith("start\n"))

    def test_inspect_and_read_only_markdown_in_the_memory_directory(self) -> None:
        self.directory.mkdir(parents=True)
        self.index.write_text("- [Build](build.md)")
        (self.directory / "build.md").write_text("Run make build.")
        (self.directory / "settings.env").write_text("private")
        self.assertIn("build.md", self.memory.inspect())
        self.assertNotIn("settings.env", self.memory.inspect())
        self.assertEqual(self.memory.read_topic("build"), "Run make build.")
        self.assertEqual(self.memory.read_topic("build.md"), "Run make build.")
        for topic in ("../AGENTS.md", "/tmp/x.md", "settings.env", "unknown.md", "a/b.md"):
            with self.subTest(topic=topic), self.assertRaises(ValueError):
                self.memory.read_topic(topic)

    def test_does_not_follow_file_or_directory_links_or_a_replaced_workspace(self) -> None:
        outside = self.parent / "outside.md"
        outside.write_text("never read this")
        (self.root / "AGENTS.md").symlink_to(outside)
        self.directory.mkdir(parents=True)
        self.index.symlink_to(outside)
        self.assertEqual(self.memory.instructions(), "")
        self.assertEqual(self.memory.index(), "")
        with self.assertRaises(ValueError):
            self.memory.read_topic("MEMORY")
        self.directory.rename(self.root / "old")
        self.directory.symlink_to(self.parent)
        with self.assertRaises(ValueError):
            self.memory.read_topic("outside")
        self.root.rename(self.parent / "moved")
        self.root.mkdir()
        (self.root / "AGENTS.md").write_text("other project")
        self.assertEqual(self.memory.instructions(), "")
