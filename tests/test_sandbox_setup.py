"""Exercise the private control channel for /sandbox without provisioning."""

import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_agent.sandbox_setup import Sandbox, serve
from coding_agent.settings import read_profile, save_profile


class Controls(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.workspace = self.home / "app"
        self.workspace.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        self.pin = {"image": "arn:aws:lambda:us-west-2:123456789012:microvm-image:app", "version": "1"}
        self.data = {"profile": "", "region": "us-west-2", "pins": {"single": self.pin}}
        self.control = Sandbox(self.workspace)

    def test_no_implicit_grants_and_explicit_revocation(self):
        self.assertEqual(self.control.handle({"action": "status"})["source"], "Unconfigured")
        self.control.handle({"action": "save", "data": self.data})
        state = self.control.handle({"action": "status"})
        self.assertFalse(state["allowed"])
        self.assertIn(self.pin["image"], state["destination"])
        self.assertTrue(self.control.handle({"action": "allow", "destination": state["destination"]})["allowed"])
        self.assertFalse(self.control.handle({"action": "revoke"})["allowed"])
        self.control.handle({"action": "local"})
        self.assertEqual(read_profile()["execution"], "local")

    def test_reviewed_image_cannot_change_before_allow(self):
        self.control.handle({"action": "save", "data": self.data})
        old = self.control.handle({"action": "status"})
        self.pin["version"] = "2"
        self.control.handle({"action": "save", "data": self.data})
        with self.assertRaises(ValueError):
            self.control.handle({"action": "allow", "destination": old["destination"]})
        self.assertFalse(self.control.handle({"action": "status"})["allowed"])

    def test_invalid_shell_pins_do_not_block_local_or_revoking_a_saved_grant(self):
        self.control.handle({"action": "save", "data": self.data})
        saved = self.control.handle({"action": "status"})
        self.control.handle({"action": "allow", "destination": saved["destination"]})
        with patch.dict(os.environ, {"CIPHER_MICROVM_PROFILES": "invalid-secret"}):
            state = self.control.handle({"action": "status"})
            self.assertEqual(state["source"], "Unavailable")
            self.assertNotIn("invalid-secret", json.dumps(state))
            self.assertFalse(state["destination"])
            self.assertTrue(state["notice"])
            self.assertFalse(self.control.handle({"action": "revoke"})["allowed"])
            self.assertEqual(self.control.handle({"action": "local"}), {"mode": "local"})
        self.assertFalse(self.control.handle({"action": "status"})["allowed"])
        self.assertEqual(read_profile()["execution"], "local")

    def test_provisioning_alone_cannot_select_or_trust_an_image(self):
        with patch("coding_agent.sandbox_setup.Deployment") as deploy:
            deploy.return_value.plan.return_value = {"text": "show", "token": "reviewed"}
            deploy.return_value.apply.return_value = self.data
            result = self.control.handle({"action": "plan", "region": "us-west-2", "profile": "",
                                          "toolchain": "cipher-base", "namespaces": False, "role": ""})
            self.assertEqual(result["token"], "reviewed")
            deploy.return_value.apply.assert_not_called()
            self.control.handle({"action": "cancel"})
            with self.assertRaises(ValueError):
                self.control.handle({"action": "apply", "token": "reviewed"})
            deploy.return_value.apply.assert_not_called()
            self.assertFalse(read_profile())

    def test_protocol_never_exposes_keys_or_dispatches_unknown_requests(self):
        save_profile({"logfire_token": "dummy-logfire-secret"}, credential=("openai", "sensitive"))
        output = io.StringIO()
        serve(self.workspace, io.StringIO('{"action":"status"}\n{"action":"unknown"}\n'), output)
        text = output.getvalue()
        self.assertNotIn("sensitive", text)
        self.assertNotIn("dummy-logfire-secret", text)
        self.assertIn("error", json.loads(text.splitlines()[-1]))
