"""Run only inside the same disposable Linux environment as test_microvm_linux."""

import os
import pwd
import sys
import tempfile
import time
import unittest
from pathlib import Path

from coding_agent.microvm_runner import Runner


@unittest.skipUnless(sys.platform == "linux" and os.environ.get("CIPHER_MICROVM_SMOKE") == "1",
                     "Requires an explicitly selected disposable Linux guest")
class WriterIsolation(unittest.TestCase):
    def test_child_network_home_files_and_cleanup_stay_private(self):
        self.assertEqual(os.geteuid(), 0)
        user = pwd.getpwnam("cipher")
        self.assertGreater(user.pw_uid, 0)
        top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        top.chmod(0o711)
        home = top / "home"
        home.mkdir(mode=0o700)
        os.chown(home, user.pw_uid, user.pw_gid)
        account = pwd.struct_passwd((*user[:5], str(home), user.pw_shell))
        root = Runner(top / "project", account)
        self.addCleanup(root.close)
        self.assertTrue(root.initialize("key", {"files": []})["isolation_verified"])
        ids = ("a" * 32, "b" * 32)
        for identifier in ids:
            self.assertTrue(root.fork("key", identifier, False)["isolation_verified"])
        left, right = (root.child("key", identifier) for identifier in ids)
        for writer in (left, right):
            writer.prepare("key", "server", {"name": "service", "arguments": {
                "name": "web", "action": "start", "ready_port": 18765,
                "argv": ["python3", "-m", "http.server", "18765", "--bind", "127.0.0.1"],
            }})
            writer.execute("key", "server")
        for writer in (left, right):
            self.assertIn('"ready"', self.finish(writer, "server")["result"])
        for directory in (left.root, Path(left.account.pw_dir)):
            (directory / "marker").write_text("left")
        command = f"""
set -eu
if cat '{left.root}/marker' || cat '{left.account.pw_dir}/marker'; then exit 1; fi
echo right > marker
echo private > "$HOME/marker"
"""
        self.run_shell(right, command)
        self.assertEqual((left.root / "marker").read_text(), "left")
        self.assertEqual((Path(left.account.pw_dir) / "marker").read_text(), "left")
        root.discard("key", ids[0])
        self.run_shell(right, """python3 -c "import urllib.request; assert urllib.request.urlopen(
            'http://127.0.0.1:18765/marker').read().strip() == b'right'" """)
        right.end_task("key", {"keep": []})
        self.assertEqual(root.merge("key", ids[1])["changes"], ["marker"])
        self.run_shell(root, "echo updated > marker")

    def run_shell(self, writer, command):
        key = str(len(writer.calls))
        writer.prepare("key", key, {"name": "bash", "arguments": {"command": command}})
        writer.execute("key", key)
        outcome = self.finish(writer, key)
        self.assertEqual(outcome["exit_code"], 0, outcome)

    def finish(self, writer, key):
        deadline = time.monotonic() + 20
        while (outcome := writer.status("key", key))["state"] == "running":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)
        self.assertEqual(outcome["state"], "completed", outcome)
        return outcome
