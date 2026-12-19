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

    def test_store_must_be_outside_workspace_and_symlinks_do_not_bypass_it(self):
        with self.assertRaises(ValueError):
            TrustStore(self.root / "grants").grant(self.command())
        link = self.root.parent / "link"
        link.symlink_to(self.root)
        with self.assertRaises(ValueError):
            TrustStore(link / "grants").grant(self.command())
