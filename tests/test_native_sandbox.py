import os
import shutil
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_agent import native_sandbox as native
from coding_agent.task_workspace import TaskWorkspace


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

    def test_bubblewrap_requires_the_selected_directory_instead_of_falling_back_to_home(self):
        folder = self.copy / "nested project"
        folder.mkdir()
        with patch.object(os, "access", return_value=True):
            sandbox = native.NativeSandbox(self.copy, system="linux")
        self.addCleanup(sandbox.close)
        command, directory, _ = sandbox._command(["/bin/pwd"], folder)
        flags = command[:command.index("--")]
        self.assertIn("--chdir", flags)
        self.assertEqual(flags[flags.index("--chdir") + 1], str(folder))
        self.assertEqual(directory, folder)

    def test_child_cannot_read_credentials_by_file_environment_or_inherited_descriptor(self):
        secret = self.root / ".env"
        secret.write_text("TEST_TOKEN=private-value")
        workspace = TaskWorkspace(self.root)
        self.addCleanup(workspace.close)
        sandbox = native.NativeSandbox(workspace.prepare())
        self.addCleanup(sandbox.close)
        sandbox.verify()
        code = """
import os, sys
from pathlib import Path
for path in (Path('.env'), Path(sys.argv[1])):
    try:
        path.read_bytes()
    except OSError:
        continue
    raise RuntimeError("credential file visible")
if "TEST_TOKEN" in os.environ:
    raise RuntimeError("host environment visible")
try:
    info = os.fstat(int(sys.argv[2]))
except OSError:
    pass
else:
    if (info.st_dev, info.st_ino) == (int(sys.argv[3]), int(sys.argv[4])):
        raise RuntimeError("host file descriptor visible")
"""
        with secret.open("rb") as handle, patch.dict(os.environ, TEST_TOKEN="private-value"):
            fd = handle.fileno()
            os.set_inheritable(fd, True)
            info = os.fstat(fd)
            cmd, cwd, opts = sandbox.launch(
                [sys._base_executable, "-IS", "-c", code, str(secret), str(fd), str(info.st_dev), str(info.st_ino)],
                workspace.path,
            )
            # Even an adapter whose normal policy allows inheritance must close extra handles.
            options = {"close_fds": False, **opts}
            result = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=10, **options)
            self.assertEqual(result.returncode, 0, result.stderr)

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

    def test_a_failed_probe_explains_the_launcher_error_and_stays_disabled(self):
        with patch.object(os, "access", return_value=True):
            sandbox = native.NativeSandbox(self.copy, system="linux")
        self.addCleanup(sandbox.close)
        failed = subprocess.CompletedProcess([], 1, stderr=b"bwrap: No permissions for namespaces\n")
        with patch.object(subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(native.IsolationError, "No permissions for namespaces"):
                sandbox.verify()
        with self.assertRaises(native.IsolationError):
            sandbox.launch(["/bin/true"], self.copy)

    def test_linux_mounts_the_alias_of_a_managed_python_installation(self):
        prefix = self.root / "cpython-3.12.11"
        (prefix / "bin").mkdir(parents=True)
        (prefix / "bin/python3.12").touch()
        alias = self.root / "cpython-3.12"
        alias.symlink_to(prefix)
        interpreter = str(alias / "bin/python3.12")
        with patch.object(os, "access", return_value=True):
            sandbox = native.NativeSandbox(self.copy, system="linux")
        self.addCleanup(sandbox.close)
        with patch.object(sys, "base_prefix", str(prefix)), patch.object(sys, "_base_executable", interpreter):
            command, _, _ = sandbox._command([interpreter], self.copy)
        targets = {command[i + 2] for i, flag in enumerate(command) if flag == "--ro-bind"}
        self.assertIn(str(prefix), targets)
        self.assertIn(str(alias), targets)
        self.assertNotIn(str(self.root), targets)
