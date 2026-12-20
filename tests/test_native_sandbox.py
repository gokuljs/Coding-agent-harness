import os
import shutil
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from coding_agent import native_sandbox as native


class NativeTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.copy = self.root / "copy"
        self.copy.mkdir()
        self.outside = self.root / "outside"
        self.outside.write_text("protected")

    def test_unavailable_launcher_never_falls_back_to_the_host(self):
        with self.assertRaises(native.IsolationError):
            native.NativeSandbox(self.copy, system="unknown")

    def test_children_can_edit_copy_but_cannot_read_or_change_host_files_or_connect(self):
        if sys.platform == "linux" and not shutil.which("bwrap"):
            self.skipTest("bubblewrap unavailable")
        sandbox = native.NativeSandbox(self.copy)
        self.addCleanup(sandbox.close)
        sandbox.verify()
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        (self.copy / "link").symlink_to(self.outside)
        code = """
import socket, sys
from pathlib import Path
for path in (Path(sys.argv[1]), Path("link")):
    try:
        path.read_text()
    except OSError:
        pass
    else:
        raise RuntimeError("outside read")
    try:
        path.write_text("replaced")
    except OSError:
        pass
    else:
        raise RuntimeError("outside write")
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[2])), timeout=.5)
except OSError:
    pass
else:
    raise RuntimeError("outbound network")
Path("result").write_text("done")
"""
        cmd, cwd, opts = sandbox.launch(
            ["/bin/sh", "-c", '"$@"', "child", sys._base_executable, "-IS", "-c", code,
             str(self.outside), str(listener.getsockname()[1])], self.copy)
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=10, **opts)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.copy / "result").read_text(), "done")
        self.assertEqual(self.outside.read_text(), "protected")
        self.assertNotEqual(opts["env"]["HOME"], os.environ["HOME"])
