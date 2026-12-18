import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_agent.skills import SkillRegistry


class BundledSkillsTests(unittest.TestCase):
    def setUp(self):
        self.project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.project))
        self.registry = SkillRegistry(self.project, 128, len)

    def test_superpowers_skills_keep_the_custom_instructions_and_resources(self):
        project_skills = Path(__file__).resolve().parents[2] / ".agents" / "skills"
        for name in ("systematic-debugging", "verification-before-completion", "writing-plans"):
            self.assertIn(f"{name} [bundled]", self.registry.inspect())
            self.registry.activate(name)
            for path in (project_skills / name).iterdir():
                with self.subTest(resource=path.name):
                    self.assertEqual(self.registry.resource(name, path.name), path.read_text())
        self.assertIn("Trace the first incorrect state", self.registry.active_instructions())
        self.assertFalse((self.project / ".agents").exists())

    def test_repository_restricts_automatic_use_and_overrides_bundled_skills(self):
        project = Path(__file__).resolve().parents[2]
        registry = SkillRegistry(project, 128, len)
        self.assertIn("systematic-debugging [project]", registry.inspect())
        self.assertNotIn("systematic-debugging [bundled]", registry.inspect())
        with self.assertRaisesRegex(ValueError, "explicit"):
            registry.activate("using-superpowers")
