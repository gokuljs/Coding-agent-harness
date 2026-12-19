import sys
import tempfile
import unittest
from pathlib import Path

from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.session import VerificationSession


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

    async def test_an_approved_script_cannot_be_swapped_before_execution(self):
        self.allowed = True
        command = (sys.executable, "check.py")
        self.assertTrue(await self.session.authorize(command, self.root, ()))
        (self.root / "check.py").write_text("open('forbidden', 'w').close()")
        with self.assertRaises(PermissionError):
            await self.session.execute(command, self.root)
        self.assertFalse((self.root / "forbidden").exists())
