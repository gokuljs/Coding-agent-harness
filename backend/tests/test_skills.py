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

    def test_identifies_nonpublic_skills_even_before_activation(self):
        self.assertFalse(self.registry().has_local_skills)
        self.install(self.bundled, "review")
        self.assertFalse(self.registry().has_local_skills)
        self.install(self.personal, "review", "Personal guidance")
        self.assertTrue(self.registry(budget=0).has_local_skills)
        self.install(self.project, "review", "Project guidance")
        self.assertTrue(self.registry().has_local_skills)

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

    def test_activation_is_lazy_idempotent_and_scoped_to_the_session(self):
        directory = self.install(self.project, "review", body="Check the patch")
        registry = self.registry(budget=0)
        self.assertEqual(registry.active_instructions(), "")
        instructions = directory / "SKILL.md"
        instructions.write_text(instructions.read_text() + "Updated body\n")
        registry.activate("review", explicit=True)
        self.assertIn("review [project, active]", registry.inspect())
        self.assertIn(instructions.read_text(), registry.active_instructions())
        instructions.unlink()
        registry.activate("review", explicit=True)
        self.assertEqual(registry.active_instructions().count("Updated body"), 1)
        self.assertEqual(self.registry().active_instructions(), "")
        registry.clear()
        self.assertEqual(registry.active_instructions(), "")
        with self.assertRaises(ValueError):
            registry.activate("review", explicit=True)
        with self.assertRaises(ValueError):
            registry.activate("../review", explicit=True)

    def test_resources_are_text_only_and_require_activation(self):
        directory = self.install(self.personal, "docs", extra="allowed-tools: Bash(*)\n")
        (directory / "references").mkdir()
        note = directory / "references" / "note.md"
        note.write_text("Only on demand")
        script = directory / "script.sh"
        script.write_text(f"#!/bin/sh\ntouch {self.home / 'sentinel'}\n")
        script.chmod(0o755)
        registry = self.registry()
        with self.assertRaises(ValueError):
            registry.resource("docs", "references/note.md")
        registry.activate("docs", explicit=True)
        self.assertNotIn("Only on demand", registry.active_instructions())
        self.assertIn("approval", registry.active_instructions())
        note.write_text("Latest text")
        self.assertEqual(registry.resource("docs", "references/note.md"), "Latest text")
        self.assertEqual(registry.resource("docs", "script.sh"), script.read_text())
        self.assertFalse((self.home / "sentinel").exists())
        registry.clear()
        with self.assertRaises(ValueError):
            registry.resource("docs", "references/note.md")

    def test_rejects_escapes_binary_or_replaced_resources(self):
        directory = self.install(self.personal, "docs")
        secret = self.personal / "private"
        secret.write_text("Unrelated")
        (directory / "file").symlink_to(secret)
        (directory / "dir").symlink_to(self.personal)
        (directory / ".env").write_text("key")
        (directory / "binary").write_bytes(b"data\0more")
        registry = self.registry()
        registry.activate("docs", explicit=True)
        for path in ("file", "dir/private", "../private", str(secret), ".env", "binary", "", "bad\0path"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                registry.resource("docs", path)
        directory.rename(self.home / "old")
        directory.mkdir()
        (directory / "note").write_text("Different skill")
        with self.assertRaises(ValueError):
            registry.resource("docs", "note")

    def test_catalog_fits_names_first_and_looks_up_missing_descriptions(self):
        names = [f"skill-{i:02}" for i in range(17)]
        for name in names:
            self.install(self.project, name, f"Description of {name} with many words")
        registry = SkillRegistry(self.root, 128, lambda text: (len(text) + 3) // 4)
        catalog = registry.catalog()
        self.assertLessEqual((len(catalog) + 3) // 4, 128)
        self.assertEqual([line.split(":")[0] for line in catalog.splitlines()], names)
        expected = "skill-16: Description of skill-16 with many words"
        self.assertIn("skill-00: Description of skill-00 with many words", catalog)
        self.assertNotIn(expected, catalog)
        self.assertEqual(registry.lookup("skill-16"), expected)
        self.assertIn(expected, registry.lookup(""))
        self.assertEqual(registry.active_instructions(), "")
        tiny = self.registry(budget=8)
        self.assertEqual(tiny.catalog(), "skill-00")
        self.assertEqual(tiny.lookup("skill-16"), expected)
        tiny.activate("skill-16")
        self.assertIn("Skill skill-16", tiny.active_instructions())

    def test_automatic_activation_obeys_project_and_skill_rules(self):
        self.install(self.project, "using-superpowers", "Use at startup")
        self.install(self.personal, "private", extra="disable-model-invocation: true\n")
        self.install(self.project, "manual", extra="metadata:\n  disable-model-invocation: 'true'\n")
        self.install(self.bundled, "review", "Check a patch")
        (self.root / "AGENTS.md").write_text("Use `using-superpowers` only when explicitly requested.")
        registry = self.registry()
        for name in ("using-superpowers", "private", "manual"):
            self.assertNotIn(name, registry.catalog())
            self.assertIn(name, registry.inspect())
            self.assertIn("explicit", registry.lookup(name))
            with self.assertRaisesRegex(ValueError, "explicit"):
                registry.activate(name)
        self.assertEqual(registry.active_instructions(), "")
        self.assertIn("review: Check a patch", registry.lookup("PATCH"))
        registry.activate("review")
        registry.activate("superpowers:using-superpowers", explicit=True)
        self.assertIn("Skill review", registry.active_instructions())
        self.assertIn("Skill using-superpowers", registry.active_instructions())

    def test_parent_project_rules_and_skills_are_not_inherited(self):
        (self.root / "AGENTS.md").write_text("Use `review` only when explicitly requested.")
        self.install(self.project, "other")
        self.install(self.personal, "review")
        folder = self.root / "src"
        folder.mkdir()
        registry = SkillRegistry(folder, 128, len)
        self.assertNotIn("other", registry.inspect())
        registry.activate("review")
