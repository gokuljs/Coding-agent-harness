import os
import pwd
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class IsolationTests(unittest.TestCase):
    def setUp(self):
        from coding_agent.microvm_isolation import Isolation
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.account = pwd.struct_passwd(("cipher", "*", 1000, 1000, "cipher", str(self.home), "/bin/bash"))
        self.guard = Isolation(self.project, self.account)

    def test_no_manager_can_start_without_verification(self):
        with self.assertRaises(PermissionError):
            self.guard.launch(["bash"], self.project)
        self.assertFalse(self.guard.ready)

    def test_a_failing_probe_never_enables_commands(self):
        with patch("coding_agent.microvm_isolation.private_network", return_value="net:[8]"), \
                patch("coding_agent.microvm_isolation.subprocess.run") as probe:
            probe.return_value.returncode = 1
            with self.assertRaises(PermissionError):
                self.guard.verify()
        self.assertFalse(self.guard.ready)
        self.assertEqual(self.guard.failure_stage, "process")

    def test_launcher_uses_fixed_supervisor_scrubs_secrets_and_checks_the_thread_namespace(self):
        with patch("coding_agent.microvm_isolation.private_network", return_value="net:[8]"), \
                patch("coding_agent.microvm_isolation.subprocess.run") as probe, \
                patch.dict(os.environ, {"AWS_SECRET_ACCESS_KEY": "never inherit"}):
            probe.return_value.returncode = 0
            self.guard.verify()
            with patch("os.readlink", return_value="net:[9]"), self.assertRaises(PermissionError):
                self.guard.launch(["echo"], self.project)
            with patch("os.readlink", return_value="net:[8]"):
                args, directory, options = self.guard.launch(["bash", "-c", "echo hi"], self.project)
                self.assertEqual(args[0], "/usr/bin/unshare")
                self.assertIn("--kill-child", args)
                self.assertIn("--mount-proc", args)
                self.assertIn("-IS", args)
                self.assertEqual(args[-3:], ["bash", "-c", "echo hi"])
                self.assertEqual(directory, Path("/"))
                self.assertEqual(options["env"]["HOME"], str(self.home))
                self.assertNotIn("AWS_SECRET_ACCESS_KEY", options["env"])
                with self.assertRaises(PermissionError):
                    self.guard.launch(["echo"], self.home)

    @unittest.skipIf(sys.platform == "linux", "Exercise the wrong platform on non-Linux hosts")
    def test_unsupported_platform_stays_disabled(self):
        with self.assertRaises(PermissionError):
            self.guard.verify()
        self.assertFalse(self.guard.ready)

    def test_pid_one_reaps_orphans_until_the_owned_command_finishes(self):
        from coding_agent.microvm_isolation import _supervise
        with patch("os.wait", side_effect=[(8, 0), (2, 7 << 8)]):
            self.assertEqual(_supervise(2), 7)
        with patch("os.wait", return_value=(2, signal.SIGTERM)):
            self.assertEqual(_supervise(2), 128 + signal.SIGTERM)

    def test_clear_capabilities_are_required_before_execution(self):
        from coding_agent.microvm_isolation import _check_caps
        status = "CapInh: 0\nCapPrm: 0\nCapEff: 0\nCapAmb: 0\n"
        _check_caps(status)
        for invalid in ("", status.replace("CapEff: 0", "CapEff: 10"), status.replace("CapPrm: 0", "CapPrm: 1")):
            with self.assertRaises(PermissionError):
                _check_caps(invalid)
