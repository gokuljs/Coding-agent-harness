"""Check the approval handshake without contacting AWS."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from coding_agent.microvm import IsolationUnavailable, MicroVMTools, RemoteError, RemoteHTTPError
from coding_agent.microvm_policy import ISOLATION_REQUIRED
from coding_agent.sandbox_status import monitor_sandboxes


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.requests = []
        self.initialized = {}
        self.prepared = {"approval": "Review", "auto_eligible": True}
        aws = Mock()
        aws.run_microvm.return_value = {"microvmId": "fake", "endpoint": "fixture.on.aws"}
        aws.create_microvm_auth_token.return_value = {"authToken": {"X-aws-proxy-auth": "test"}}

        def request(endpoint, aws_token, control_token, path, body):
            self.requests.append((path, body))
            responses = {"/health": {"ready": True}, "/initialize": self.initialized,
                         "/prepare": self.prepared, "/end_task": {"ended": True}}
            return responses[path]

        self.tools = MicroVMTools(self.root, "region", "arn:aws:lambda:region:image", "1", aws=aws, request=request)
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=self.enterContext(tempfile.TemporaryDirectory())))
        self.tools.request_upload = AsyncMock(return_value="approved")
        self.addAsyncCleanup(self.tools.close)

    async def test_old_or_unverified_guests_cannot_self_approve_or_launch(self):
        self.initialized["isolation_verified"] = "yes"
        events = []
        with monitor_sandboxes(events.append):
            with self.assertRaisesRegex(RemoteError, "isolation"):
                await self.tools.prepare("bash", {"command": "ls"})
            await self.tools.active_workspace()
        self.assertEqual([e["status"] for e in events], ["pending", "checking", "blocked"])
        self.assertFalse(self.tools.automatic_ready)
        with self.assertRaisesRegex(RemoteError, "isolation"):
            await self.tools.processes.start("verify", ["test"])
        self.assertFalse((await self.tools.prepare("write", {"path": "a", "content": "ok"})).auto_eligible)

    async def test_legacy_image_explains_how_to_restore_command_isolation(self):
        self.initialized.update(ready=True)
        self.tools.activity = Mock()
        with self.assertRaisesRegex(IsolationUnavailable, "image 1 did not report command isolation") as raised:
            await self.tools.prepare("bash", {"command": "pwd"})
        self.assertIn("enable_runner_namespaces=true", str(raised.exception))
        self.assertIn("/sandbox", str(raised.exception))
        self.tools.activity.assert_any_call("Guest commands disabled", str(raised.exception))
        self.assertFalse(self.tools.automatic_ready)
        self.assertNotIn("/prepare", [path for path, body in self.requests])

    async def test_runner_stage_is_reported_without_trusting_a_guest_message(self):
        self.initialized.update(isolation_verified=False, isolation_failure="network")
        with self.assertRaisesRegex(IsolationUnavailable, "network setup"):
            await self.tools.processes.start("verify", ["test"])
        self.assertFalse(self.tools.automatic_ready)

    async def test_unknown_probe_diagnostics_never_reach_the_operator(self):
        self.initialized.update(isolation_verified=False, isolation_failure="PRIVATE")
        with self.assertRaises(IsolationUnavailable) as raised:
            await self.tools.prepare("bash", {"command": "pwd"})
        self.assertEqual(str(raised.exception), ISOLATION_REQUIRED)

    async def test_verified_isolation_survives_prompts_but_not_guest_shutdown(self):
        events = []
        self.initialized["isolation_verified"] = True
        self.tools._trusted_image = False
        with monitor_sandboxes(events.append):
            await self.tools.ensure_started()
            await self.tools.end_task(set())
            await self.tools.ensure_started()
            self.assertEqual([e["status"] for e in events], ["pending", "checking", "verified"])
            self.assertFalse(self.tools.automatic_ready)
            await self.tools.close()
            self.assertEqual(events[-1]["status"], "pending")

    async def test_heartbeat_revokes_stale_verification_until_the_guest_recovers(self):
        self.initialized["isolation_verified"] = True
        checked = asyncio.Event()
        events = []

        async def offline(path):
            checked.set()
            raise RemoteError("offline")

        with monitor_sandboxes(events.append), patch("coding_agent.microvm._HEARTBEAT_SECONDS", 0.01):
            await self.tools.ensure_started()
            with patch.object(self.tools, "_send", offline):
                await asyncio.wait_for(checked.wait(), 1)
            self.assertEqual(events[-1]["status"], "blocked")
            await self.tools.active_workspace()
            self.assertEqual(events[-1]["status"], "verified")
            with patch.object(self.tools, "_send", return_value={"ready": False}), self.assertRaises(RemoteError):
                await self.tools.active_workspace()
            self.assertEqual(events[-1]["status"], "blocked")

    async def test_rejected_isolation_probe_reports_blocked_only_for_the_failed_fork(self):
        self.initialized["isolation_verified"] = True
        events = []
        with monitor_sandboxes(events.append):
            await self.tools.ensure_started()
            error = RemoteHTTPError(409, ISOLATION_REQUIRED)
            with patch.object(self.tools, "_send", side_effect=error), self.assertRaises(RemoteHTTPError):
                await self.tools.fork_workspace()
            self.assertEqual([e["status"] for e in events[-3:]], ["checking", "blocked", "verified"])

    async def test_fork_checks_are_part_of_the_shared_guest_status(self):
        self.initialized["isolation_verified"] = True
        events = []
        with monitor_sandboxes(events.append):
            await self.tools.ensure_started()

            async def respond(path, data=None):
                if path == "/fork":
                    return {"workspace_id": data["workspace_id"], "isolation_verified": False}
                if path.endswith("/workspace"):
                    return {"files": []}
                if path == "/discard":
                    return {"discarded": True}
                self.fail(path)

            with patch.object(self.tools, "_send", respond):
                child = await self.tools.fork_workspace()
                self.assertEqual(events[-1]["status"], "blocked")
                await child.discard_workspace()
                self.assertEqual(events[-1]["status"], "verified")
                await self.tools.fork_workspace()
                await self.tools.close()
                self.assertEqual(events[-1]["status"], "pending")

    async def test_automatic_requires_agreement_and_never_covers_external_requests(self):
        self.initialized["isolation_verified"] = True
        for name, arguments, expected in (
            ("write", {"path": "a", "content": "abc"}, True),
            ("bash", {"command": "pytest"}, True),
            ("bash", {"command": "git reset --hard"}, False),
            ("service", {"action": "start", "name": "web", "argv": ["npm", "start"]}, True),
            ("verify_http", {"url": "http://127.0.0.1:9000"}, True),
            ("browser", {"url": "http://localhost:9000", "share_screenshot": True}, False),
            ("browser", {"url": "http://localhost:9000", "extra_origins": ["https://example.org"]}, False),
            ("verify_http", {"url": "https://example.org"}, False),
            ("delete", {"path": "x"}, False),
        ):
            with self.subTest(name=name):
                self.assertIs((await self.tools.prepare(name, arguments)).auto_eligible, expected)
        self.assertTrue(self.tools.automatic_ready)
        self.prepared.pop("auto_eligible")
        self.assertFalse((await self.tools.prepare("bash", {"command": "pytest"})).auto_eligible)
        await self.tools.end_task({"web"})
        self.assertEqual(self.requests[-1], ("/end_task", {"keep": ["web"]}))

    async def test_no_guest_is_started_just_to_clean_up(self):
        await self.tools.end_task(set())
        self.assertFalse(self.requests)

    async def test_checkout_settings_cannot_choose_an_automatic_image_or_receive_personal_registries(self):
        settings = {"CIPHER_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-west-2:123:microvm-image:test",
                    "CIPHER_MICROVM_IMAGE_VERSION": "1.0"}
        self.initialized["isolation_verified"] = True
        for trusted in (False, True):
            env = {"XDG_CONFIG_HOME": os.environ["XDG_CONFIG_HOME"]}
            if trusted:
                env.update(settings)
            with patch.dict(os.environ, env, clear=True):
                tools = MicroVMTools.configured(self.root, settings)
            self.addAsyncCleanup(tools.close)
            tools.request_upload = self.tools.request_upload
            tools._aws = self.tools._aws
            tools._request = self.tools._request
            with patch("coding_agent.microvm.personal_registries", return_value={"example.org": "npm"}):
                action = await tools.prepare("bash", {"command": "test"})
                self.assertIs(action.auto_eligible, trusted)
                config = [body for path, body in self.requests if path == "/initialize"][-1]
                self.assertIs("example.org" in config["registries"], trusted)

    async def test_unconfirmed_task_cleanup_terminates_the_guest(self):
        self.initialized["isolation_verified"] = True
        await self.tools.ensure_started()
        with patch.object(self.tools, "_send", side_effect=RemoteError("offline")):
            with self.assertRaises(RemoteError):
                await self.tools.end_task(set())
        self.tools._aws.terminate_microvm.assert_called_once_with(microvmIdentifier="fake")
