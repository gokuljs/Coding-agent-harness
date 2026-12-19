import sys
import tempfile
import unittest
from pathlib import Path

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.session import VerificationSession
from coding_agent.feedback.state import CheckResult


class VerificationSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.engine = FeedbackEngine(self.root)
        self.approvals = []

        async def approve(resolve):
            self.approvals.append(await resolve())
            return self.allowed

        self.allowed = False
        self.session = VerificationSession(self.engine, approve)
        self.addAsyncCleanup(self.session.close)
        (self.root / "pyproject.toml").touch()
        (self.root / "code.py").write_text("wrong")
        (self.root / ".cipher").mkdir()
        (self.root / ".cipher/feedback.toml").write_text(
            '[lsp]\nenabled = false\n[build]\nenabled = false\n[lint]\nenabled = false\n[tests]\n'
            f'command = ["{sys.executable}", "check.py"]\n'
        )
        (self.root / "check.py").write_text("""
from pathlib import Path
Path('checked').touch()
ok = Path('code.py').read_text() == 'right'
print('1 passed in 0.1s' if ok else '1 failed in 0.1s')
raise SystemExit(0 if ok else 1)
""")

    async def test_denial_does_not_launch_a_checker(self):
        checks = await self.engine.dispatch("edit_batch_completed", ["code.py"])
        self.assertEqual([self.engine.state.results[c].status for c in checks], ["denied"])
        self.assertFalse((self.root / "checked").exists())
        self.assertEqual(self.approvals[0].argv, (sys.executable, "check.py"))

    async def test_real_command_observes_a_correction(self):
        self.allowed = True
        checks = await self.engine.dispatch("edit_batch_completed", ["code.py"])
        check, = checks
        self.assertEqual(self.engine.state.results[check].status, "failed")
        (self.root / "code.py").write_text("right")
        await self.engine.dispatch("file_changed", ["code.py"])
        self.assertEqual(self.engine.state.results[check].status, "stale")
        await self.engine.dispatch("completion_requested", ["code.py"])
        self.assertEqual(self.engine.state.results[check].status, "passed")

    async def test_changing_settings_invalidates_the_pass_even_with_the_same_arguments(self):
        self.allowed = True
        (self.root / "code.py").write_text("right")
        await self.engine.dispatch("file_changed", ["code.py"])
        first, = await self.engine.dispatch("edit_batch_completed", ["code.py"])
        self.assertEqual(self.engine.state.results[first].status, "passed")
        config = self.root / ".cipher/feedback.toml"
        config.write_text(config.read_text() + "# new settings\n")
        await self.engine.dispatch("file_changed", [".cipher/feedback.toml"])
        self.assertEqual(self.engine.state.results[first].status, "stale")
        second, = await self.engine.dispatch("completion_requested")
        self.assertNotEqual(first.definition, second.definition)
        self.assertEqual(self.engine.state.results[second].status, "passed")
        self.assertEqual(len(self.approvals), 2)

    async def test_disabling_verification_suppresses_automatic_commands(self):
        config = self.root / ".cipher/feedback.toml"
        config.write_text(config.read_text() + "[verification]\nenabled=false\n")
        await self.engine.before_tool("edit", {"path": "code.py"})
        await self.engine.dispatch("file_changed", ["code.py"])
        await self.engine.dispatch("edit_batch_completed", ["code.py"])
        self.assertFalse(self.approvals)

    async def test_completion_rechecks_a_replaced_checker_without_a_source_edit(self):
        self.allowed = True
        (self.root / "code.py").write_text("right")
        first, = await self.engine.dispatch("edit_batch_completed", ["code.py"])
        self.assertEqual(self.engine.state.results[first].status, "passed")
        (self.root / "check.py").write_text("raise SystemExit(1)")
        second, = await self.engine.dispatch("completion_requested", ["code.py"])
        self.assertEqual(self.engine.state.results[second].status, "failed")
        self.assertEqual(self.engine.state.results[first].status, "stale")
        self.assertEqual(len(self.approvals), 2)

    async def test_completion_requests_fresh_approval_for_a_replaced_python_module(self):
        config = self.root / ".cipher/feedback.toml"
        config.write_text(config.read_text().replace('"check.py"', '"-m", "check"'))
        self.allowed = True
        (self.root / "code.py").write_text("right")
        first, = await self.engine.dispatch("edit_batch_completed", ["code.py"])
        self.assertEqual(self.engine.state.results[first].status, "passed")
        self.allowed = False
        (self.root / "check.py").write_text("raise SystemExit(1)")
        second, = await self.engine.dispatch("completion_requested", ["code.py"])
        self.assertEqual(self.engine.state.results[second].status, "denied")
        self.assertEqual(self.engine.state.results[first].status, "stale")
        self.assertNotEqual(self.approvals[0], self.approvals[1])

    async def test_new_python_module_invalidates_a_check_in_flight(self):
        config = self.root / ".cipher/feedback.toml"
        config.write_text(config.read_text().replace('"check.py"', '"-m", "pytest"'))
        check, = self.session.provider.checks("edit_batch_completed", frozenset({"code.py"}))
        run = self.engine.state.begin(check)
        (self.root / "pytest.py").touch()
        await self.engine.dispatch("file_changed", ["pytest.py"])
        self.assertEqual(self.engine.state.results[check].status, "stale")
        self.assertFalse(self.engine.state.finish(run, CheckResult("passed")))

    async def test_invalid_config_file_cannot_run_or_block_the_edit_that_fixes_it(self):
        (self.root / "pytest.ini").symlink_to(self.root.parent / "other-project.ini")
        check, = await self.engine.dispatch("edit_batch_completed", ["code.py"])
        self.assertEqual(self.engine.state.results[check].status, "unavailable")
        self.assertEqual(self.approvals, [])
        await self.engine.before_tool("edit", {"path": "code.py"})

    async def test_workspace_executable_invalidates_the_pass_in_flight(self):
        executable = self.root / "run-check"
        executable.write_text("#!/bin/sh\necho '1 passed in 0.1s'")
        executable.chmod(0o700)
        config = self.root / ".cipher/feedback.toml"
        config.write_text(config.read_text().replace(f'"{sys.executable}", "check.py"', '"./run-check"'))
        check, = self.session.provider.checks("edit_batch_completed", frozenset({"code.py"}))
        run = self.engine.state.begin(check)
        await self.engine.dispatch("file_changed", ["other.rs"])
        self.assertEqual(self.engine.state.results[check].status, "running")
        executable.write_text("#!/bin/sh\nexit 1")
        await self.engine.dispatch("file_changed", ["run-check"])
        self.assertEqual(self.engine.state.results[check].status, "stale")
        self.assertFalse(self.engine.state.finish(run, CheckResult("passed")))

    async def test_an_approved_script_cannot_be_swapped_before_execution(self):
        self.allowed = True
        command = (sys.executable, "check.py")
        self.assertTrue(await self.session.authorize(command, self.root, ()))
        (self.root / "check.py").write_text("open('forbidden', 'w').close()")
        with self.assertRaises(PermissionError):
            await self.session.execute(command, self.root)
        self.assertFalse((self.root / "forbidden").exists())
