from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coding_agent.microvm import MicroVMTools, RemoteConnectionError, RemoteError


class FakeAWS:
    def __init__(self):
        self.launches = []
        self.terminated = []

    def run_microvm(self, **kwargs):
        self.launches.append(kwargs)
        return {"microvmId": "mvm-123", "endpoint": "fixture.lambda-microvm.us-east-1.on.aws"}

    def create_microvm_auth_token(self, **kwargs):
        return {"authToken": {"X-aws-proxy-auth": "aws-sandbox-token"}}

    def terminate_microvm(self, **kwargs):
        self.terminated.append(kwargs["microvmIdentifier"])

    def get_microvm(self, **kwargs):
        return {"state": "TERMINATED"}


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_launches_lazily_reuses_workspace_and_terminates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "note.txt").write_text("example")
            (root / ".env").write_text("private")
            aws = FakeAWS()
            requests = []

            def request(endpoint, aws_token, control_token, route, data):
                self.assertTrue(endpoint.startswith("https://"))
                self.assertEqual(aws_token, "aws-sandbox-token")
                self.assertTrue(control_token)
                requests.append((route, data))
                if route == "/health":
                    return {"ready": True}
                if route == "/prepare":
                    return {"approval": "Edit note.txt"}
                if route.startswith("/calls/"):
                    return {"state": "completed", "started": True, "result": "updated"}
                return {}

            remote = MicroVMTools(
                root, "us-east-1", "arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher", "1",
                aws=aws, request=request,
            )
            self.assertFalse(aws.launches)
            first = await remote.prepare("edit", {"path": "note.txt"})
            second = await remote.prepare("read", {"path": "note.txt"})
            self.assertEqual(len(aws.launches), 1)
            self.assertEqual(first.approval, "Edit note.txt")
            self.assertEqual(await first.execute(), "updated")
            self.assertEqual(await second.execute(), "updated")
            self.assertEqual(
                [x["path"] for path, data in requests if path == "/initialize" for x in data["files"]],
                ["note.txt"],
            )
            await remote.close()
            self.assertEqual(aws.terminated, ["mvm-123"])
            with self.assertRaisesRegex(RemoteError, "closed"):
                await remote.prepare("read", {"path": "note.txt"})

    async def test_lost_execution_response_checks_the_original_call(self):
        with tempfile.TemporaryDirectory() as directory:
            aws = FakeAWS()
            dispatches = []

            def request(endpoint, aws_token, control_token, route, data):
                if route == "/health":
                    return {"ready": True}
                if route == "/execute":
                    dispatches.append(data["call_id"])
                    raise RemoteConnectionError("response lost")
                if route.startswith("/calls/"):
                    self.assertEqual(route, f"/calls/{dispatches[0]}")
                    return {"state": "completed", "started": True, "result": "ran once"}
                return {}

            remote = MicroVMTools(
                Path(directory), "us-east-1", "arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher", "1",
                aws=aws, request=request,
            )
            self.addAsyncCleanup(remote.close)
            self.assertEqual(await (await remote.prepare("bash", {"command": "true"})).execute(), "ran once")
            self.assertEqual(len(dispatches), 1)
            self.assertEqual(aws.launches[0]["idlePolicy"]["maxIdleDurationSeconds"], 300)
