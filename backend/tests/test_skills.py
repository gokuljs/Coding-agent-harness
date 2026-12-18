import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_agent.skills import SkillRegistry


class SkillTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        self.project = self.root / ".agents" / "skills"
        self.personal = self.home / ".cipher" / "skills"
        self.bundled = self.home / "bundle"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch("coding_agent.skills.registry.BUNDLED", self.bundled))

    def registry(self, budget=1000):
        return SkillRegistry(self.root, token_budget=budget, count_tokens=len)

    def install(self, base, name, description="A skill", body="Instructions", extra=""):
        directory = base / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}\n"
        )
        return directory

    def test_first_valid_source_wins_without_modifying_lower_priority_files(self):
        self.install(self.bundled, "review", "Bundled review")
        personal = self.install(self.personal, "review", "Personal review")
        self.install(self.project, "review", "Project review")
        self.install(self.bundled, "test")
        self.install(self.bundled, "debug", "Bundled debugger")
        self.install(self.personal, "debug", ">\n  Trace the\n  cause.")
        view = self.registry().inspect()
        self.assertIn("review [project] · Project review", view)
        self.assertIn("debug [personal] · Trace the cause.", view)
        self.assertIn("test [bundled]", view)
        self.assertNotIn("Bundled review", view)
        self.assertNotIn("Personal review", view)
        self.assertIn("Personal review", (personal / "SKILL.md").read_text())

    def test_missing_directories_are_not_created(self):
        self.assertEqual(self.registry().inspect(), "No skills found.")
        self.assertFalse(self.project.exists())
        self.assertFalse(self.personal.exists())

    def test_discovery_reads_only_metadata_and_never_runs_code(self):
        sentinel = self.home / "sentinel"
        directory = self.install(self.project, "check", "A safe description")
        (directory / "run.sh").write_text(f"#!/bin/sh\ntouch {sentinel}\n")
        (directory / "run.sh").chmod(0o755)
        # An invalid UTF-8 byte after the header must not stop discovery.
        with (directory / "SKILL.md").open("ab") as stream:
            stream.write(b"\xff")
        self.install(self.project, "evil", f"!!python/object/apply:os.system ['touch {sentinel}']")
        view = self.registry().inspect()
        self.assertIn("check [project]", view)
        self.assertNotIn("evil", view)
        self.assertNotIn("Instructions", view)
        self.assertFalse(sentinel.exists())

    def test_malformed_entries_do_not_break_discovery(self):
        self.install(self.project, "wrong", extra="name: different\n")
        self.install(self.project, "unterminated", extra="x: [\n")
        self.install(self.project, "no-description", "''")
        self.install(self.project, "bad--name")
        self.install(self.project, "long", "a" * 1025)
        self.install(self.project, "broken", "invalid", extra="x: " + "a" * 20000 + "\n")
        self.install(self.personal, "broken", "Valid fallback")
        self.assertEqual(self.registry().inspect(), "broken [personal] · Valid fallback")

    def test_no_linked_directories_files_or_special_files(self):
        external = self.install(self.home, "external")
        self.project.mkdir(parents=True)
        (self.project / "external").symlink_to(external)
        for name in ("linked", "pipe"):
            (self.project / name).mkdir()
        (self.project / "linked" / "SKILL.md").symlink_to(external / "SKILL.md")
        os.mkfifo(self.project / "pipe" / "SKILL.md")
        (self.home / ".cipher").symlink_to(self.root / ".agents")
        self.assertEqual(self.registry().inspect(), "No skills found.")
