import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from coding_agent.feedback.permissions import TrustStore, VerificationCommand


class TrustTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "work"
        self.root.mkdir()
        self.executable = self.root / "test"
        self.executable.write_text("#!/bin/sh\nexit 1")
        self.executable.chmod(0o700)
        self.store = TrustStore(self.root.parent / "grants")
        self.script = self.root / "test.sh"
        self.script.touch()

    def command(self):
        return VerificationCommand.local(self.root, [str(self.executable), "test.sh"], self.root, [self.script])

    def test_approval_is_bound_to_exact_request_and_definitions(self):
        command = self.command()
        self.assertFalse(self.store.trusted(command))
        self.store.grant(command)
        self.assertTrue(TrustStore(self.root.parent / "grants").trusted(self.command()))
        for field, new in (("workspace", "/elsewhere"), ("argv", ("new",)), ("cwd", "/elsewhere"),
                           ("environment", "microvm"), ("image_version", "v2")):
            self.assertFalse(self.store.trusted(replace(command, **{field: new})))
        for definition in (self.script, self.executable, self.root / "package.json", self.root / ".cipher/feedback.toml"):
            definition.parent.mkdir(exist_ok=True)
            with self.subTest(definition=definition):
                self.store.grant(self.command())
                definition.write_text("changed")
                self.assertFalse(self.store.trusted(self.command()))

    def test_package_scripts_and_config_arguments_are_part_of_the_grant(self):
        manager = self.root / "npm"
        manager.write_text("#!/bin/sh\nexit 1")
        manager.chmod(0o700)
        (self.root / "package.json").write_text(
            """{"scripts":{"test":"node 'verify file.js' --config=checks.yml && ./after.sh && test-runner"}}"""
        )
        (self.root / "node_modules/.bin").mkdir(parents=True)
        files = [self.root / name for name in ("verify file.js", "checks.yml", "after.sh", "node_modules/.bin/test-runner")]
        for path in files:
            path.touch()
        for search in (None, "/usr/bin:/bin"):
            def command():
                return VerificationCommand.local(
                    self.root, [str(manager), "run", "test"], self.root, search_path=search,
                )

            for path in files:
                with self.subTest(path=path, search_path=search):
                    self.store.grant(command())
                    path.write_text(path.read_text() + "changed")
                    self.assertFalse(self.store.trusted(command()))

    def test_python_module_and_package_sources_are_bound_without_importing_them(self):
        cwd = self.root / "app"
        package = cwd / "tasks"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("raise AssertionError('imported during discovery')")
        for option in (("-B", "-m", "tasks.verify"), ("-mtasks.verify",)):
            for search in (None, "/usr/bin:/bin"):
                def command():
                    return VerificationCommand.local(self.root, [sys.executable, *option], cwd, search_path=search)

                for name in ("__init__.py", "verify.py", "verify/__init__.py", "verify/__main__.py"):
                    with self.subTest(option=option, search=search, name=name):
                        path = package / name
                        path.parent.mkdir(exist_ok=True)
                        path.touch(exist_ok=True)
                        self.store.grant(command())
                        path.write_text(path.read_text() + "\n# revised")
                        self.assertFalse(self.store.trusted(command()))

    def test_new_local_pytest_module_requires_approval(self):
        argv = [sys.executable, "-m", "pytest", "-q"]
        self.store.grant(VerificationCommand.local(self.root, argv, self.root))
        (self.root / "pytest.py").write_text("# local test launcher")
        self.assertFalse(self.store.trusted(VerificationCommand.local(self.root, argv, self.root)))

    def test_python_module_definitions_must_stay_in_the_workspace(self):
        (self.root / "tasks").symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            VerificationCommand.local(self.root, [sys.executable, "-m", "tasks.verify"], self.root)

    def test_configuration_changes_before_launch_invalidate_the_approval(self):
        def command():
            return VerificationCommand.local(self.root, [str(self.executable), "--config=rules.yml"], self.root)

        for name in ("rules.yml", "pytest.ini", "eslint.config.cjs", "vitest.config.ts"):
            path = self.root / name
            with self.subTest(name=name):
                before = command()
                path.touch()
                after = command()
                self.assertNotEqual(before, after)
                path.write_text("modified")
                self.assertNotEqual(command(), after)

    def test_store_must_be_outside_workspace_and_symlinks_do_not_bypass_it(self):
        with self.assertRaises(ValueError):
            TrustStore(self.root / "grants").grant(self.command())
        link = self.root.parent / "link"
        link.symlink_to(self.root)
        with self.assertRaises(ValueError):
            TrustStore(link / "grants").grant(self.command())
