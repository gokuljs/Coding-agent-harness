from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from coding_agent.microvm import MicroVMTools, _request
from coding_agent.microvm_runner import RunnerServer


class FakeAWS:
    def __init__(self):
        self.launch_count = 0
        self.terminated = []

    def run_microvm(self, **kwargs):
        self.launch_count += 1
        return {"microvmId": "mvm-fixture", "endpoint": "fixture.lambda-microvm.us-east-1.on.aws"}

    def create_microvm_auth_token(self, **kwargs):
        return {"authToken": {"X-aws-proxy-auth": "fixture-proxy-token"}}

    def terminate_microvm(self, *, microvmIdentifier):
        self.terminated.append(microvmIdentifier)

    def get_microvm(self, **kwargs):
        return {"state": "TERMINATED"}


class MicroVMFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_guest_edit_changes_local_file_only_after_reviewed_patch_is_applied(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local = root / "local"
            guest = root / "guest"
            local.mkdir()
            note = local / "note.txt"
            note.write_text("original\n")

            with RunnerServer(("127.0.0.1", 0), guest) as runner:
                server = threading.Thread(target=runner.serve_forever, daemon=True)
                server.start()
                aws = FakeAWS()

                def bridge(endpoint, aws_token, control_token, path, data):
                    self.assertEqual(endpoint, "https://fixture.lambda-microvm.us-east-1.on.aws")
                    self.assertEqual(aws_token, "fixture-proxy-token")
                    return _request(f"http://127.0.0.1:{runner.server_port}", aws_token, control_token, path, data)

                remote = MicroVMTools(
                    local, "us-east-1", "arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher", "1",
                    aws=aws, request=bridge,
                )
                try:
                    self.assertEqual(aws.launch_count, 0)
                    proposed = await remote.prepare("edit", {
                        "path": "note.txt", "old_text": "original", "new_text": "guest change",
                    })
                    self.assertEqual(aws.launch_count, 1)
                    self.assertIn("+guest change", proposed.approval or "")
                    self.assertEqual((guest / "note.txt").read_text(), "original\n")

                    self.assertIn("Updated note.txt", await proposed.execute())
                    self.assertEqual((guest / "note.txt").read_text(), "guest change\n")
                    self.assertEqual(note.read_text(), "original\n")

                    reviewed = await remote.review_patch()
                    self.assertIsNotNone(reviewed)
                    self.assertIn("-original", reviewed.preview)
                    self.assertIn("+guest change", reviewed.preview)
                    self.assertEqual(note.read_text(), "original\n")

                    original = list(remote.original_upload)
                    self.assertEqual(original, remote.baseline)
                    await reviewed.apply()
                    self.assertNotEqual(remote.baseline, original)
                    update = await remote.prepare("edit", {
                        "path": "note.txt", "old_text": "guest change", "new_text": "second change",
                    })
                    await update.execute()
                    follow_up = await remote.review_patch()
                    self.assertIn("-guest change", follow_up.preview)
                    self.assertEqual(remote.original_upload, original)
                    self.assertEqual(note.read_text(), "guest change\n")
                finally:
                    try:
                        await remote.close()
                    finally:
                        runner.shutdown()
                        server.join(5)

                self.assertEqual(aws.launch_count, 1)
                self.assertEqual(aws.terminated, ["mvm-fixture"])
