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
        self.search = {"action": "discover", "region": "us-west-2", "profile": ""}
        self.plan = {"action": "plan", "region": "us-west-2", "profile": "",
                     "toolchain": "cipher-base", "namespaces": False, "role": ""}

    @patch("coding_agent.sandbox_setup.discover_deployment")
    def test_discovery_offers_an_existing_image_without_saving_or_uploading(self, lookup):
        lookup.return_value = {"account": "123456789012", "data": self.data}
        self.control.handle({"action": "status"})
        lookup.assert_not_called()
        state = self.control.handle(self.search)
        self.assertEqual(state["source"], "Discovered")
        self.assertEqual(state["pins"], self.data["pins"])
        self.assertEqual(state["account"], "123456789012")
        self.assertFalse(state["allowed"])
        self.assertFalse(read_profile())
        with self.assertRaisesRegex(ValueError, "existing sandbox"):
            self.control.handle(self.plan)
        self.control.handle({"action": "save", "data": self.data})
        saved = self.control.handle({"action": "status"})
        self.assertEqual(saved["source"], "Saved")
        self.assertFalse(saved["allowed"])
        self.assertFalse(saved["managed"])
        lookup.assert_called_once()

    @patch("coding_agent.sandbox_setup.Deployment")
    @patch("coding_agent.sandbox_setup.discover_deployment")
    def test_a_failed_or_changed_search_never_provisions(self, lookup, deploy):
        lookup.return_value = {"account": "123456789012", "data": None}
        self.assertEqual(self.control.handle(self.search)["source"], "No images")
        with self.assertRaisesRegex(ValueError, "existing sandbox"):
            self.control.handle({**self.plan, "profile": "other"})
        lookup.side_effect = ValueError("Check your sign-in.")
        failed = self.control.handle(self.plan)
        self.assertEqual(failed["source"], "Lookup failed")
        self.assertIn("sign-in", failed["notice"])
        with self.assertRaisesRegex(ValueError, "existing sandbox"):
            self.control.handle(self.plan)
        lookup.side_effect = None
        self.control.handle(self.search)
        lookup.return_value = {"account": "123456789012", "data": self.data}
        self.assertEqual(self.control.handle(self.plan)["source"], "Discovered")
        deploy.assert_not_called()
        self.assertFalse(read_profile())

    @patch("coding_agent.sandbox_setup.discover_deployment")
    def test_shell_configuration_wins_over_network_discovery(self, lookup):
        with patch.dict(os.environ, CIPHER_MICROVM_IMAGE_ARN=self.pin["image"], CIPHER_MICROVM_IMAGE_VERSION="1"):
            self.assertEqual(self.control.handle(self.search)["source"], "Shell")
        lookup.assert_not_called()

    @patch("coding_agent.sandbox_setup.Deployment")
    def test_only_the_original_terraform_target_can_be_updated(self, deploy):
        self.control.handle({"action": "save", "data": self.data})
        with self.assertRaisesRegex(ValueError, "existing sandbox"):
            self.control.handle(self.plan)
        folder = self.home / ".config/cipher/terraform-123456789012-us-west-2"
        folder.mkdir()
        (folder / "terraform.tfstate").write_text("{}")
        self.assertTrue(self.control.handle({"action": "status"})["managed"])
        deploy.return_value.account = "999999999999"
        with self.assertRaisesRegex(ValueError, "account changed"):
            self.control.handle(self.plan)
        deploy.return_value.plan.assert_not_called()
        deploy.return_value.account = "123456789012"
        self.control.handle(self.plan)
        deploy.return_value.plan.assert_called_once()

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
        with patch("coding_agent.sandbox_setup.Deployment") as deploy, \
                patch("coding_agent.sandbox_setup.discover_deployment",
                      return_value={"account": "123456789012", "data": None}):
            self.control.handle(self.search)
            deploy.return_value.account = "123456789012"
            deploy.return_value.plan.return_value = {"text": "show", "token": "reviewed"}
            deploy.return_value.apply.return_value = self.data
            result = self.control.handle(self.plan)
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
