import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from coding_agent.feedback.providers import ProviderSet


class LintTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.commands = []
        self.result = SimpleNamespace(stdout="", stderr="", exit_code=0, timed_out=False, truncated=False)
        self.providers = ProviderSet(self.root, SimpleNamespace(root=self.root), self.authorize, self.execute)
        self.addAsyncCleanup(self.providers.close)

    async def authorize(self, argv, cwd, definitions):
        self.commands.append((argv, cwd, definitions))
        return True

    async def execute(self, argv, cwd):
        return self.result

    async def lint(self, *paths):
        check, = [c for c in self.providers.checks("edit_batch_completed", frozenset(paths))
                  if c.name.startswith("lint:")]
        return await self.providers.run(check)

    async def test_ruff_lints_batch_once_and_preserves_rule_and_location(self):
        config = self.root / "pyproject.toml"
        config.write_text("[tool.ruff]\nfix = true\n")
        item = {"code": "F401", "location": {"row": 12, "column": 4}, "message": "Unused import",
                "filename": str(self.root / "a.py")}
        self.result.stdout = json.dumps([item, item])
        self.result.exit_code = 1
        report = await self.lint("a.py", "b.py")
        (argv, cwd, definitions), = self.commands
        self.assertEqual(argv[0], "ruff")
        self.assertIn("--no-fix", argv)
        self.assertEqual(cwd, self.root)
        self.assertIn(config, definitions)
        self.assertEqual(report.status, "failed")
        violation, = report.findings
        self.assertEqual((violation.code, violation.path, violation.line, violation.column), ("F401", "a.py", 12, 4))

    async def test_automatic_lint_declines_explicit_file_fixes(self):
        (self.root / "pyproject.toml").touch()
        (self.root / ".cipher").mkdir()
        (self.root / ".cipher/feedback.toml").write_text('[lint]\ncommand=["ruff","check","--fix"]')
        self.assertEqual((await self.lint("x.py")).status, "denied")
        self.assertFalse(self.commands)
