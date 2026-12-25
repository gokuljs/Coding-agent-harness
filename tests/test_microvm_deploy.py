"""The approved plan and the packages it references must survive review unchanged."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_agent.microvm_deploy import Deployment, ProvisionError
from coding_agent.settings import read_profile


class Provisioning(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.home / "project"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "TF_CLI_ARGS": "-destroy"}, clear=True))
        self.account = self.enterContext(patch("coding_agent.microvm_deploy._account", return_value="123456789012"))
        self.run = self.enterContext(patch("coding_agent.microvm_deploy.subprocess.run", side_effect=self.command))
        self.failure = ""
        self.applied = 0
        self.image = "arn:aws:lambda:us-west-2:123456789012:microvm-image:test"
        self.deploy = Deployment(self.project, profile="work", region="us-west-2", toolchain="cipher-python")

    def command(self, argv, *, cwd, env, **kwargs):
        self.assertNotIn("TF_CLI_ARGS", env)
        self.assertEqual(env["AWS_PROFILE"], "work")
        self.assertFalse(cwd.is_relative_to(self.project))
        self.assertNotIn("-auto-approve", argv)
        step = argv[1]
        result = ""
        if step == "-I":
            Path(argv[3]).write_bytes(b"ZIP")
        elif step == "plan":
            (cwd / "cipher.plan").write_bytes(b"plan")
        elif step == "show":
            result = "Review: bucket, IAM, image"
        elif step == "apply":
            self.applied += 1
            self.assertEqual(argv[-1], "cipher.plan")
        elif step == "output":
            result = json.dumps({"aws_region": {"value": "us-west-2"},
                                 "microvm_image_arn": {"value": self.image},
                                 "microvm_image_version": {"value": "1"}})
        return type("Result", (), {"stdout": result, "returncode": int(step == self.failure)})()

    def test_no_approval_never_creates_resources(self):
        review = self.deploy.plan()
        self.assertIn("Review: bucket, IAM, image", review["text"])
        self.assertIn("123456789012", review["text"])
        self.assertEqual(self.applied, 0)
        with self.assertRaises(ProvisionError):
            self.deploy.apply("")
        self.assertEqual(self.applied, 0)
        self.assertFalse(read_profile())

    def test_plan_artifact_and_identity_changes_require_fresh_review(self):
        for name in ("cipher.plan", "cipher-python.zip", "main.tf"):
            review = self.deploy.plan()
            (self.deploy.folder / name).write_text("new")
            with self.assertRaises(ProvisionError):
                self.deploy.apply(review["token"])
        review = self.deploy.plan()
        self.account.return_value = "999999999999"
        with self.assertRaises(ProvisionError):
            self.deploy.apply(review["token"])
        self.assertEqual(self.applied, 0)

    def test_failed_apply_consumes_approval_and_retry_requires_new_plan(self):
        review = self.deploy.plan()
        self.failure = "apply"
        with self.assertRaisesRegex(ProvisionError, "apply"):
            self.deploy.apply(review["token"])
        self.failure = ""
        with self.assertRaises(ProvisionError):
            self.deploy.apply(review["token"])
        self.assertEqual(self.applied, 1)
        retry = self.deploy.plan()
        output = self.deploy.apply(retry["token"])
        self.assertEqual(output["pins"]["single"]["image"], self.image)
        self.assertEqual(output["profile"], "work")
        self.assertEqual(self.applied, 2)
        self.assertFalse(read_profile())

    def test_unexpected_aws_account_blocks_output(self):
        review = self.deploy.plan()
        self.image = self.image.replace("123456789012", "999999999999")
        with self.assertRaises(ProvisionError):
            self.deploy.apply(review["token"])
        self.assertFalse(read_profile())
