"""A private source copy must neither lose nor expand an existing Local grant."""

import tempfile
import unittest
from pathlib import Path

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.permissions import TrustStore
from coding_agent.feedback.session import VerificationSession
from coding_agent.task_workspace import TaskWorkspace


class PromptTrustTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "checkout"
        self.package = self.root / "src" / "app"
        self.package.mkdir(parents=True)
        self.trust = TrustStore(self.root.parent / "trust")
        (self.package / "check").write_text("#!/bin/sh\nexit 0\n")
        (self.package / "check").chmod(0o755)
        (self.package / "rules").write_text("check source")
        (self.package / "package.json").write_text("{}")

    def copy(self, source=None):
        work = TaskWorkspace(source or self.root)
        self.addCleanup(work.close)
        return work.prepare()

    async def resolve(self, source, *, absolute=False):
        checks = VerificationSession(FeedbackEngine(source), self.fail)
        self.addAsyncCleanup(checks.close)
        checks.workspace = self.root
        cwd = source / "src" / "app"
        argv = (str(cwd / "check"), str(cwd / "rules")) if absolute else ("./check", "rules")
        return await checks._resolve(argv, cwd, (cwd / "package.json",))

    async def test_grants_match_the_checkout_and_fresh_prompt_and_specialist_copies(self):
        first = self.copy()
        command = await self.resolve(first)
        self.assertEqual(command.cwd, str(self.package))
        self.assertNotIn(str(first), command.preview)
        self.trust.grant(command)
        for source in (self.root, self.copy(), self.copy(first)):
            self.assertTrue(self.trust.trusted(await self.resolve(source)))

    async def test_private_absolute_arguments_use_the_same_logical_paths_in_previews_and_trust(self):
        first = self.copy()
        command = await self.resolve(first, absolute=True)
        self.assertNotIn(str(first), command.preview)
        self.assertIn(str(self.package / "check"), command.preview)
        self.trust.grant(command)
        self.assertTrue(self.trust.trusted(await self.resolve(self.copy(), absolute=True)))
        self.assertFalse(self.trust.trusted(await self.resolve(first)))

    async def test_private_absolute_executable_grant_cannot_be_used_for_a_live_checkout_executable(self):
        source = self.copy()
        checks = VerificationSession(FeedbackEngine(source), self.fail)
        self.addAsyncCleanup(checks.close)
        checks.workspace = self.root
        cwd = source / "src" / "app"
        self.trust.grant(await checks._resolve((str(cwd / "check"),), cwd, ()))
        with self.assertRaises(ValueError):
            await checks._resolve((str(self.package / "check"),), cwd, ())

    async def test_replacing_the_private_directory_invalidates_in_flight_approval(self):
        source = self.copy()
        approved = await self.resolve(source)
        cwd = source / "src" / "app"
        old = cwd.with_name("old")
        cwd.rename(old)
        cwd.mkdir()
        for path in old.iterdir():
            path.rename(cwd / path.name)
        self.assertNotEqual(approved, await self.resolve(source))

    async def test_grant_hashes_private_definitions_and_executable_instead_of_live_checkout(self):
        source = self.copy()
        self.trust.grant(await self.resolve(source))
        for name in ("package.json", "rules", "check"):
            with self.subTest(name=name):
                path = source / "src" / "app" / name
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                self.assertFalse(self.trust.trusted(await self.resolve(source)))
                path.write_bytes(original)
        (self.package / "rules").write_text("new unapproved host rule")
        self.assertTrue(self.trust.trusted(await self.resolve(source)))
        self.assertFalse(self.trust.trusted(await self.resolve(self.copy())))

    async def test_replacing_a_host_package_or_the_entire_workspace_invalidates_a_grant(self):
        source = self.copy()
        self.trust.grant(await self.resolve(source))
        self.package.rename(self.package.with_name("old"))
        self.package.mkdir()
        updated = await self.resolve(source)
        self.assertFalse(self.trust.trusted(updated))
        self.trust.grant(updated)
        self.root.rename(self.root.with_name("old"))
        self.package.mkdir(parents=True)
        self.assertFalse(self.trust.trusted(await self.resolve(source)))

    async def test_checkout_symlinks_cannot_redirect_directory_identity(self):
        source = self.copy()
        folder = self.package.parent
        target = self.root.parent / "other"
        folder.rename(target)
        folder.symlink_to(target, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            await self.resolve(source)

    async def test_a_new_private_package_can_be_checked_before_it_exists_in_the_checkout(self):
        source = self.copy()
        self.package.rename(self.package.with_name("old"))
        self.trust.grant(await self.resolve(source))
        self.package.mkdir()
        self.assertFalse(self.trust.trusted(await self.resolve(source)))
