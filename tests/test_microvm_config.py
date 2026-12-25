"""Check sandbox configuration without starting AWS or importing project credentials."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_agent.microvm import MicroVMTools
from coding_agent.microvm_config import configure, describe, from_outputs, selected
from coding_agent.settings import read_profile

REGION = "us-east-1"
IMAGE = "arn:aws:lambda:us-east-1:123456789012:microvm-image:cipher"
PIN = {"image": IMAGE, "version": "1.0"}


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.home / "project"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))

    def test_discover_aws_profile_and_region_without_a_network_call(self):
        (self.home / ".aws").mkdir()
        (self.home / ".aws/config").write_text("[profile work]\nregion=us-east-1\n")
        with patch.dict(os.environ, AWS_PROFILE="work"):
            info = describe(self.project)
            self.assertEqual((info["profile"], info["region"]), ("work", REGION))
            self.assertEqual(info["source"], "Unconfigured")
        self.assertFalse(read_profile())

    def test_established_image_is_saved_without_launch_or_implicit_upload(self):
        with patch("coding_agent.microvm.MicroVMTools._client") as client:
            configure(self.project, {"profile": "work", "region": REGION, "pins": {"single": PIN}})
            self.assertEqual(read_profile()["execution"], "microvm")
            tools = MicroVMTools.configured(self.project, {})
            tools.require_trusted_image()
            self.assertEqual(tools.aws_profile, "work")
            self.assertIsNone(tools.profile)
            self.assertFalse(tools.upload_access().allowed)
            client.assert_not_called()

    def test_auto_selection_and_override_only_use_pinned_profiles(self):
        (self.project / "app").mkdir()
        (self.project / "app/package.json").write_text("{}")
        pins = {"cipher-base": PIN, "cipher-web": dict(PIN, image=IMAGE + "-web")}
        expected = {"region": REGION, "pins": pins, "profile": ""}
        configure(self.project, expected)
        self.assertEqual(MicroVMTools.configured(self.project, {}).profile, "cipher-web")
        configure(self.project, {**expected, "override": "cipher-base"})
        self.assertEqual(MicroVMTools.configured(self.project, {}).profile, "cipher-base")
        with self.assertRaisesRegex(ValueError, "approved"):
            configure(self.project, {**expected, "override": "cipher-unknown"})
        with self.assertRaisesRegex(ValueError, "approved"):
            selected(self.project, {"pins": {"cipher-base": PIN}})
        with patch.dict(os.environ, CIPHER_MICROVM_PROFILES=json.dumps(pins)):
            self.assertEqual(MicroVMTools.configured(self.project, {}).profile, "cipher-web")
        self.assertEqual(describe(self.project)["override"], "cipher-base")

    def test_reject_bad_output_or_version_and_preserve_working_image(self):
        outputs = {"aws_region": {"value": REGION},
                   "microvm_profiles": {"value": {"cipher-base": PIN}}}
        configure(self.project, from_outputs(outputs))
        saved = read_profile()
        for invalid in (dict(PIN, version="latest"), dict(PIN, image=IMAGE.replace(REGION, "us-west-2")),
                        dict(PIN, image=IMAGE + "\n"), {"image": IMAGE}, {"image": IMAGE, "version": 2}):
            with self.subTest(pin=invalid), self.assertRaises(ValueError):
                configure(self.project, {"region": REGION, "pins": {"single": invalid}})
        self.assertEqual(read_profile(), saved)

    def test_terraform_discovery_offers_pins_without_trusting_them(self):
        output = {"aws_region": {"value": REGION}, "microvm_image_arn": {"value": IMAGE},
                  "microvm_image_version": {"value": "1.0"}}
        file = self.home / "tfstate"
        file.write_text(json.dumps({"outputs": output}))
        with patch("coding_agent.microvm_config.STATE", file):
            info = describe(self.project)
            self.assertEqual(info["source"], "Terraform suggestion")
            self.assertEqual(info["pins"]["single"], PIN)
            with self.assertRaises(ValueError):
                MicroVMTools.configured(self.project, {})
        self.assertFalse(read_profile())
