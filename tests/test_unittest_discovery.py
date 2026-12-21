import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from coding_agent.feedback.configuration import Settings
from coding_agent.feedback.discovery import discover
from coding_agent.feedback.providers import testing


CASE = """import unittest

class TodoTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(1 + 1, 2)
"""


class UnittestDiscovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "pyproject.toml").write_text('[project]\nname = "todo"\n')
        (self.root / "tests").mkdir()
        self.test = self.root / "tests/test_todo.py"
        self.test.write_text(CASE)

    def command(self, *paths, settings=Settings(), completing=True):
        package, = discover(self.root)
        return testing.command(package, settings, tuple(map(Path, paths)), completing=completing)

    def run_suite(self, argv):
        self.assertEqual(argv[:3], ("python", "-m", "unittest"))
        run = subprocess.run([sys.executable, *argv[1:]], cwd=self.root, capture_output=True,
                             text=True, timeout=10)
        return testing.report("python", SimpleNamespace(stdout=run.stdout, stderr=run.stderr,
                                                       exit_code=run.returncode), Path("."))

    def test_new_project_runs_stdlib_tests_without_a_package_initializer(self):
        result = self.run_suite(self.command("pyproject.toml", "todo.py", "tests/test_todo.py"))
        self.assertEqual(result.status, "passed", result.summary)
        self.assertIn("1 passed", result.summary)

    def test_targeted_run_excludes_an_unrelated_failure_until_full_verification(self):
        (self.root / "tests/test_other.py").write_text(
            "from unittest import TestCase\n"
            "class OtherTests(TestCase):\n"
            "    def test_other(self): self.fail('unrelated failure')\n"
        )
        settings = Settings(full_suite="always")
        single = self.command("todo.py", settings=settings, completing=False)
        self.assertEqual(self.run_suite(single).status, "passed")
        full = self.run_suite(self.command("todo.py", settings=settings))
        self.assertEqual(full.status, "failed")
        self.assertIn("1 failed", full.summary)

    def test_explicit_commands_and_forbidden_suite_runs_take_precedence(self):
        custom = Settings(options={"tests": {"command": ["python", "verify.py"]}})
        self.assertEqual(self.command("todo.py", settings=custom), ("python", "verify.py"))
        self.assertEqual(self.command("pyproject.toml", settings=Settings(full_suite="never")), ())
        (self.root / "tests/test_other.py").write_text(CASE)
        targeted = self.command("todo.py", "other.py", settings=Settings(full_suite="never"))
        self.assertEqual(targeted[-2:], ("tests/test_other.py", "tests/test_todo.py"))

    def test_ambiguous_or_mixed_suites_keep_pytest(self):
        for name, text in (
            ("pytest.ini", ""),
            ("pyproject.toml", "[tool.pytest.ini_options]\n"),
            ("requirements.txt", "pytest>=8\n"),
            ("tests/conftest.py", ""),
            ("tests/test_todo.py", CASE + "\ndef test_another(): pass\n"),
            ("tests/test_todo.py", CASE + "\nclass TestOther:\n    def test_another(self): pass\n"),
            ("tests/test_todo.py", "import unittest\n\ndef test_add(): pass\n"),
            ("tests/test_todo.py", CASE + "\nimport pytest\n"),
            ("tests/test_broken.py", "syntax error"),
            ("tests/test_other.py", "def test_another(): pass\n"),
            ("outside_test.py", "def test_another(): pass\n"),
        ):
            with self.subTest(name=name, text=text):
                path = self.root / name
                original = path.read_text() if path.exists() else None
                path.write_text(text)
                self.assertEqual(self.command("todo.py")[2], "pytest")
                if original is None:
                    path.unlink()
                else:
                    path.write_text(original)

    def test_indirect_and_oversized_sources_are_not_evidence(self):
        outside = Path(self.enterContext(TemporaryDirectory())) / "other.py"
        outside.write_text(CASE)
        self.test.unlink()
        self.test.symlink_to(outside)
        self.assertEqual(self.command("todo.py")[2], "pytest")
        self.test.unlink()
        self.test.write_text(CASE + "#" * 1_000_000)
        self.assertEqual(self.command("todo.py")[2], "pytest")
