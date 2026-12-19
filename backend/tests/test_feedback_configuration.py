import tempfile
import unittest
from pathlib import Path

from coding_agent.feedback.configuration import load_settings


class SettingsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / ".cipher/feedback.toml"

    def test_overrides_and_defaults(self):
        defaults = load_settings(self.root)
        self.assertTrue(defaults.active("tests"))
        self.assertEqual(defaults.max_repair_attempts, 3)
        self.assertFalse(self.path.parent.exists())
        self.path.parent.mkdir()
        self.path.write_text('[tests]\nstrategy="integration"\ncommand=["uv","run","pytest"]\n[lint]\nenabled=false')
        settings = load_settings(self.root)
        self.assertEqual(settings.strategy, "integration")
        self.assertEqual(settings.command("tests"), ("uv", "run", "pytest"))
        self.assertFalse(settings.active("lint"))

    def test_bad_config_or_grants_are_rejected(self):
        self.path.parent.mkdir()
        for content in ('[', '[feedback]\nmax_repair_attempts=4', '[feedback]\ntrusted=true',
                        '[trust]\nallow=["bash"]', '[tests]\ncommand="pytest"', '[lint]\nenabled="off"',
                        '[memory]\nrequire_approval=false', '[tests]\nstrategy="maybe"'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                self.path.write_text(content)
                load_settings(self.root)
