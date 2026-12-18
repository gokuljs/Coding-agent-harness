from __future__ import annotations

import base64
import json
import shutil
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path

from coding_agent.microvm_runner import RunnerServer


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        arena = tempfile.TemporaryDirectory()
        self.addCleanup(arena.cleanup)
        self.root = Path(arena.name) / "workspace"
        self.server = RunnerServer(("127.0.0.1", 0), self.root)
        self.addCleanup(self.server.server_close)
        server = threading.Thread(target=self.server.serve_forever)
        server.start()
        self.addCleanup(server.join, 5)
        self.addCleanup(self.server.shutdown)
        self.token = "a" * 32

    def request(self, method: str, path: str, body: dict | None = None, *, auth: bool = True):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Authorization": f"Bearer {self.token}"} if auth else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()

    def initialize(self, *files: dict) -> None:
        self.assertEqual(self.request("POST", "/initialize", {"files": list(files)}), (200, {"ready": True}))

    @staticmethod
    def file(path: str, data: bytes, *, kind: str = "file", mode: int = 0o644) -> dict:
        return {"path": path, "kind": kind, "mode": mode, "data": base64.b64encode(data).decode("ascii")}

    def finish(self, call_id: str, *, expected: tuple[str, ...] = ("completed", "failed")) -> dict:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status, call = self.request("GET", f"/calls/{call_id}")
            self.assertEqual(status, 200, call)
            if call["state"] in expected:
                return call
            time.sleep(0.02)
        self.fail(f"Timed out waiting for {call_id}")

    def test_initialize_requires_auth_and_retry_keeps_workspace(self) -> None:
        self.assertEqual(self.request("GET", "/health", auth=False), (200, {"ready": True}))
        self.assertEqual(self.request("POST", "/initialize", {"files": []}, auth=False)[0], 401)
        self.initialize(self.file("note", b"initial"))
        self.assertEqual(self.request("GET", "/workspace", auth=False)[0], 401)
        (self.root / "note").write_bytes(b"kept")
        self.initialize(self.file("note", b"initial"))
        self.assertEqual(self.request("GET", "/workspace"), (200, {"files": [self.file("note", b"kept")]}))

    def test_initialize_rejects_escaping_paths_and_symlink_ancestors(self) -> None:
        for files in (
            [self.file("../outside", b"no")],
            [self.file("escape", b"../outside", kind="symlink", mode=0o777)],
            [self.file("link", b"folder", kind="symlink", mode=0o777), self.file("link/inside", b"no")],
        ):
            with self.subTest(files=files):
                self.assertEqual(self.request("POST", "/initialize", {"files": files})[0], 400)
                self.assertFalse(self.root.exists())

    def test_prepared_edit_waits_for_execute_and_retry_does_not_repeat(self) -> None:
        self.initialize(self.file("note", b"old\n"))
        args = {"call_id": "turn-1", "name": "edit", "arguments": {
            "path": "note", "old_text": "old", "new_text": "new",
        }}
        status, preview = self.request("POST", "/prepare", args)
        self.assertEqual(status, 200)
        self.assertIn("+new", preview["approval"])
        self.assertEqual((self.root / "note").read_bytes(), b"old\n")
        self.assertEqual(self.request("GET", "/calls/turn-1"), (200, {"state": "pending", "started": False}))
        self.assertEqual(self.request("POST", "/execute", {"call_id": "turn-1"})[0], 200)
        call = self.finish("turn-1")
        self.assertTrue(call["started"])
        self.assertEqual(call["state"], "completed")
        self.assertEqual((self.root / "note").read_bytes(), b"new\n")
        self.assertIn("+new", call["changes"][0]["diff"])
        self.assertEqual(self.request("POST", "/execute", {"call_id": "turn-1"}), (200, call))

    @unittest.skipUnless(shutil.which("bash"), "Bash is required")
    def test_bash_reports_bounded_streams_and_exit_status(self) -> None:
        self.initialize()
        status, _ = self.request("POST", "/prepare", {
            "call_id": "bash-1", "name": "bash",
            "arguments": {"command": (
                "printf 'start%040000dAssertionError' 0; "
                "printf 'error%040000ddanger' 0 >&2; exit 3"
            )},
        })
        self.assertEqual(status, 200)
        self.request("POST", "/execute", {"call_id": "bash-1"})
        call = self.finish("bash-1")
        self.assertTrue(call["started"])
        self.assertEqual(call["exit_code"], 3)
        self.assertGreaterEqual(call["duration_ms"], 0)
        self.assertLessEqual(len(call["stdout"]), 32768)
        self.assertLessEqual(len(call["stderr"]), 32768)
        self.assertTrue(call["stdout"].startswith("start"))
        self.assertTrue(call["stdout"].endswith("AssertionError"))
        self.assertTrue(call["stderr"].startswith("error"))
        self.assertTrue(call["stderr"].endswith("danger"))
        self.assertIn("truncated", call["result"])

    @unittest.skipUnless(shutil.which("bash"), "Bash is required")
    def test_cancel_running_bash_kills_group_and_cannot_be_restarted(self) -> None:
        self.initialize()
        self.request("POST", "/prepare", {
            "call_id": "cancel-1", "name": "bash",
            "arguments": {"command": "touch started; sleep 2; touch should-not-exist"},
        })
        self.request("POST", "/execute", {"call_id": "cancel-1"})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (self.root / "started").exists():
            time.sleep(0.02)
        self.assertTrue((self.root / "started").exists())
        self.assertEqual(self.request("POST", "/cancel", {"call_id": "cancel-1"})[0], 200)
        call = self.finish("cancel-1")
        self.assertEqual(call["state"], "failed")
        self.assertTrue(call["started"])
        self.assertIn("cancelled", call["error"].lower())
        self.assertFalse((self.root / "should-not-exist").exists())
        self.assertEqual(self.request("POST", "/execute", {"call_id": "cancel-1"}), (200, call))
