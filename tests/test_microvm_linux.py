"""Opt-in smoke test for a disposable Linux machine. No AWS or upstream downloads."""

import base64
import hashlib
import io
import json
import os
import pwd
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from coding_agent.microvm_download import PackageServer
from coding_agent.microvm_registry import PUBLIC
from coding_agent.microvm_runner import Runner


def _packages():
    """Create two tiny packages and their registry responses entirely in memory."""
    package = {"name": "cipher-test", "version": "1.0.0"}
    npm = io.BytesIO()
    with tarfile.open(fileobj=npm, mode="w:gz") as archive:
        metadata = json.dumps(package).encode()
        info = tarfile.TarInfo("package/package.json")
        info.size = len(metadata)
        archive.addfile(info, io.BytesIO(metadata))
    js_path = "/cipher-test/-/cipher-test-1.0.0.tgz"
    package["dist"] = {
        "tarball": "https://registry.npmjs.org" + js_path,
        "integrity": "sha512-" + base64.b64encode(hashlib.sha512(npm.getvalue()).digest()).decode(),
    }
    index = {"name": "cipher-test", "dist-tags": {"latest": "1.0.0"}, "versions": {"1.0.0": package}}
    wheel = io.BytesIO()
    dist = "cipher_test-1.0.dist-info/"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("cipher_test.py", "value = 42\n")
        archive.writestr(dist + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(dist + "METADATA", "Metadata-Version: 2.1\nName: cipher-test\nVersion: 1.0\n")
        record = dist + "RECORD"
        archive.writestr(record, "".join(f"{path},,\n" for path in [*archive.namelist(), record]))
    py_path = "/packages/aa/bb/cc/cipher_test-1.0-py3-none-any.whl"
    html = f'<a href="https://files.pythonhosted.org{py_path}">{Path(py_path).name}</a>'
    return {
        ("registry.npmjs.org", "/cipher-test"): json.dumps(index).encode(),
        ("registry.npmjs.org", js_path): npm.getvalue(),
        ("pypi.org", "/simple/cipher-test/"): html.encode(),
        ("files.pythonhosted.org", py_path): wheel.getvalue(),
    }


def _upstream(packages):
    def client(scheme, host, port, timeout):
        connection = MagicMock()

        def request(method, path):
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 200 if (host, path) in packages else 404
            response.read.return_value = packages.get((host, path), b"")

        connection.request.side_effect = request
        return connection

    return patch("coding_agent.microvm_download.public_client", side_effect=client)


INSTALL = """
set -eu
npm install --ignore-scripts --no-audit --no-fund --no-save --no-package-lock --fetch-retries=0 cipher-test@1.0.0
test -f node_modules/cipher-test/package.json
python3 -m pip install --disable-pip-version-check --no-deps --no-cache-dir --retries 0 --target "$HOME/py" cipher-test==1.0
test -f "$HOME/py/cipher_test.py"
"""


@unittest.skipUnless(os.environ.get("CIPHER_PACKAGE_SMOKE") == "1", "Requires local npm, pip and loopback")
class PackageSmokeTests(unittest.TestCase):
    def test_manager_compatibility_without_a_guest(self):
        with tempfile.TemporaryDirectory() as folder, PackageServer(PUBLIC) as server, _upstream(_packages()):
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                (Path(folder) / "package.json").write_text("{}")
                env = dict(server.mirror.environment(), HOME=folder, PATH=os.environ["PATH"],
                           PIP_CONFIG_FILE="/dev/null", npm_config_update_notifier="false")
                result = subprocess.run(["/bin/bash", "-c", INSTALL], env=env, cwd=folder,
                                        timeout=30, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            finally:
                server.shutdown()
                worker.join()


@unittest.skipUnless(sys.platform == "linux" and os.environ.get("CIPHER_MICROVM_SMOKE") == "1",
                     "Requires an explicitly selected disposable Linux guest")
class LinuxGuestTests(unittest.TestCase):
    def setUp(self):
        self.assertEqual(os.geteuid(), 0, "The runner needs root in the disposable test guest.")
        user = pwd.getpwnam("cipher")
        self.assertGreater(user.pw_uid, 0)
        self.assertGreater(user.pw_gid, 0)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        top = Path(folder.name).resolve()
        top.chmod(0o711)
        home = top / "home"
        home.mkdir(mode=0o700)
        os.chown(home, user.pw_uid, user.pw_gid)
        account = pwd.struct_passwd((*user[:5], str(home), user.pw_shell))
        self.outside = top / "private"
        self.outside.write_text("unchanged")
        self.outside.chmod(0o666)
        self.runner = Runner(top / "project", account)
        self.enterContext(_upstream(_packages()))
        source = {"path": "package.json", "kind": "file", "mode": 0o644, "data": "e30="}
        init = self.runner.initialize("test", {"files": [source]})
        self.addCleanup(self.runner.session.close)
        self.addCleanup(lambda: self.runner.session.run(self.runner.tools.runtime.close()))
        self.assertIs(init["isolation_verified"], True, "The launch probe failed in this guest.")

    def invoke(self, name, **arguments):
        key = str(len(self.runner.calls))
        review = self.runner.prepare("test", key, {"name": name, "arguments": arguments})
        self.assertTrue(review["auto_eligible"])
        self.runner.execute("test", key)
        deadline = time.monotonic() + 65
        while (state := self.runner.status("test", key))["state"] == "running":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)
        self.assertEqual(state["state"], "completed", state)
        if name == "bash":
            self.assertEqual(state["exit_code"], 0, state)
        else:
            return json.loads(state["result"])

    def test_files_children_and_private_loopback(self):
        with socket.socket() as runner_socket:
            runner_socket.bind(("127.0.0.1", 0))
            runner_socket.listen(1)
            self.invoke("bash", command=f"""
set -eu
sh -c 'echo private-test > result'
if cat "{self.outside}" || rm package.json; then exit 1; fi
if python3 -c 'import os; os.truncate("{self.outside}", 0)'; then exit 1; fi
if python3 -c 'import os; os.open("{self.outside}", os.O_RDONLY | os.O_TRUNC)'; then exit 1; fi
python3 -c 'import socket; assert socket.socket().connect_ex(("127.0.0.1", {runner_socket.getsockname()[1]}))'
""")
        self.assertEqual(self.outside.read_text(), "unchanged")
        self.assertTrue((self.runner.root / "package.json").exists())

        # A new session and process group must not outlive the task either.
        code = (
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-m', 'http.server', '18765', '--bind', '127.0.0.1'], "
            "start_new_session=True)\ntime.sleep(60)"
        )
        service = self.invoke("service", action="start", name="web", argv=["python3", "-c", code],
                              ready_port=18765)
        self.assertEqual(service["status"], "ready", service)
        url = "http://127.0.0.1:18765/result"
        check = self.invoke("verify_http", url=url, expected_text="private-test")
        self.assertEqual(check["status"], "passed", check)
        self.runner.end_task("test", {"keep": []})
        self.assertEqual(self.invoke("verify_http", url=url)["status"], "unavailable")

    def test_npm_and_pip_accept_the_loopback_package_mirror(self):
        self.invoke("bash", command=INSTALL)
