import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_agent.microvm import MicroVMTools, RemoteError
from test_microvm_transport import FakeAWS


class ImageSelectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.profiles = {
            name: {"image": f"arn:aws:lambda:us-east-1:123456789012:microvm-image:{name}", "version": "2.0"}
            for name in ("cipher-base", "cipher-python", "cipher-fullstack")
        }

    def configured(self, **extra):
        with patch.dict(os.environ, {"CIPHER_MICROVM_PROFILES": json.dumps(self.profiles), **extra}, clear=True):
            return MicroVMTools.configured(self.root, {})

    def test_selects_a_pinned_profile_without_launching_a_guest(self):
        (self.root / "pyproject.toml").touch()
        selected = self.configured()
        self.assertEqual(selected.image, self.profiles["cipher-python"]["image"])
        self.assertEqual(selected.version, "2.0")
        self.assertIsNone(selected.vm_id)
        (self.root / "package.json").write_text("{}")
        self.assertEqual(self.configured().image, self.profiles["cipher-fullstack"]["image"])
        with self.assertRaises(ValueError):
            self.configured(CIPHER_MICROVM_PROFILE="cipher-web")
        self.profiles["cipher-fullstack"]["version"] = "latest"
        with self.assertRaises(ValueError):
            self.configured()

    def test_only_operator_supplied_profile_grants_are_used(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "CIPHER_MICROVM_IMAGE_ARN"):
                MicroVMTools.configured(self.root, {"CIPHER_MICROVM_PROFILES": json.dumps(self.profiles)})
            legacy = MicroVMTools.configured(self.root, {
                "CIPHER_MICROVM_IMAGE_ARN": self.profiles["cipher-base"]["image"],
                "CIPHER_MICROVM_IMAGE_VERSION": "1",
            })
        self.assertEqual(legacy.version, "1")

    async def test_wrong_guest_does_not_receive_workspace_data(self):
        tools = self.configured()
        calls = []

        def request(endpoint, aws_token, secret, route, data):
            calls.append(route)
            return {"ready": True, "profile": "cipher-web", "layers": ["web"]}

        tools._aws = FakeAWS()
        tools._request = request
        with self.assertRaisesRegex(RemoteError, "profile"):
            await tools.prepare("read", {"path": "note"})
        self.assertNotIn("/initialize", calls)
        self.assertEqual(tools._aws.terminated, ["mvm-123"])

    async def test_approved_image_launch_names_the_version_and_verifies_capabilities(self):
        (self.root / "pyproject.toml").touch()
        tools = self.configured()
        tools._aws = FakeAWS()
        tools._request = lambda *args: {"ready": True, "profile": "cipher-python", "layers": ["python"]}
        self.addAsyncCleanup(tools.close)
        await tools.prepare("read", {"path": "note"})
        self.assertEqual(tools._aws.launches[0]["imageVersion"], "2.0")
        self.assertEqual(tools._aws.launches[0]["imageIdentifier"], self.profiles["cipher-python"]["image"])

    def test_guest_does_not_advertise_an_unavailable_toolchain(self):
        from coding_agent.microvm_image import health

        with patch("coding_agent.microvm_image.manifest", return_value={
            "profile": "cipher-python", "layers": ["python"],
        }), patch("coding_agent.microvm_image.shutil.which",
                  side_effect=lambda tool, **kw: None if tool == "pyright-langserver" else tool):
            self.assertEqual(health()["layers"], [])
