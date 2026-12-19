import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from coding_agent.feedback.providers import ProviderSet


class TestSelection(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.config = self.root / ".cipher/feedback.toml"
        self.config.parent.mkdir()
        self.result = SimpleNamespace(exit_code=0, stdout="", stderr="", timed_out=False, truncated=False)
        self.commands = []
        self.providers = ProviderSet(self.root, SimpleNamespace(root=self.root), self.approve, self.execute)

    async def approve(self, argv, cwd, definitions):
        self.commands.append((argv, cwd))
        return True

    async def execute(self, argv, cwd):
        return self.result

    async def _run_tests(self, *files, event="edit_batch_completed"):
        selected = [c for c in self.providers.checks(event, frozenset(files)) if c.name.startswith("tests:")]
        self.assertEqual(len(selected), 1)
        return await self.providers.run(selected[0])

    async def test_targeted_selection_widens_when_any_mapping_is_unknown(self):
        (self.root / "pyproject.toml").touch()
        (self.root / "tests").mkdir()
        (self.root / "tests/test_app.py").touch()
        await self._run_tests("app.py")
        self.assertIn("tests/test_app.py", self.commands[0][0])
        await self._run_tests("app.py", "auth.py")
        self.assertNotIn("tests/test_app.py", self.commands[1][0])

    async def test_integration_during_edits_and_full_suite_before_completion(self):
        (self.root / "pyproject.toml").touch()
        (self.root / "tests/integration").mkdir(parents=True)
        self.config.write_text('[tests]\nstrategy="integration"\nfull_suite="always"\n')
        await self._run_tests("app.py")
        await self._run_tests("app.py", event="completion_requested")
        self.assertIn("tests/integration", self.commands[0][0])
        self.assertNotIn("tests/integration", self.commands[1][0])

    async def test_custom_command_respects_nested_package_root_and_empty_output_is_not_success(self):
        (self.root / "package.json").write_text("{}")
        (self.root / "nested").mkdir()
        (self.root / "nested/package.json").write_text("{}")
        self.config.write_text('[tests]\ncommand=["bun", "run", "check"]')
        result = await self._run_tests("nested/app.js")
        self.assertEqual(self.commands, [(("bun", "run", "check"), self.root / "nested")])
        self.assertEqual(result.status, "unknown")

    async def test_pytest_counts_execution_and_names_failures(self):
        (self.root / "pyproject.toml").touch()
        self.result.stdout = "....s [100%]\n4 passed, 1 skipped in 0.08s\n"
        report = await self._run_tests("app.py")
        self.assertEqual(report.status, "passed")
        self.assertIn("4 passed", report.summary)
        self.assertIn("1 skipped", report.summary)
        self.result.stdout = "FAILED tests/test_app.py::test_login - assert 3 == 1\n1 failed, 1 passed in 1.2s\n"
        self.result.exit_code = 1
        report = await self._run_tests("app.py")
        self.assertEqual(report.status, "failed")
        self.assertEqual(report.findings[0].symbol, "test_login")
        self.assertEqual(report.findings[0].path, "tests/test_app.py")

    async def test_python_discovery_and_skipped_only_runs_never_pass(self):
        (self.root / "pyproject.toml").touch()
        for text, code, status in (("no tests ran in 0.01s", 5, "unknown"),
                                   ("1 skipped in 0.07s", 0, "unknown"),
                                   ("ERROR collecting tests/test_bad.py\n1 error in 1.0s", 2, "failed"),
                                   ("0 passed in 1.0s", 0, "unknown"),
                                   ("Ran 3 tests in 0.120s\n\nOK (skipped=1)", 0, "passed")):
            self.result.stdout, self.result.exit_code = text, code
            self.assertEqual((await self._run_tests("app.py")).status, status, text)
