"""Read-only AWS discovery uses one account and distinguishes empty results from errors."""

import unittest
from unittest.mock import Mock, call, patch

from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError, ProfileNotFound

from coding_agent.microvm_discovery import discover_deployment


ACCOUNT = "123456789012"
REGION = "us-east-1"


def image(suffix="", version="1.0"):
    name = "cipher-microvm" + suffix
    return {"name": name, "imageArn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:microvm-image:{name}",
            "latestActiveImageVersion": version, "state": "CREATED"}


class ImageDiscovery(unittest.TestCase):
    def setUp(self):
        self.session = self.enterContext(patch("boto3.Session"))
        self.sts, self.images = Mock(), Mock()
        self.images.meta.partition = "aws"
        self.session.return_value.client.side_effect = lambda name, **kw: {
            "sts": self.sts, "lambda-microvms": self.images,
        }[name]
        self.sts.get_caller_identity.return_value = {"Account": ACCOUNT}
        self.lookup = self.images.list_microvm_images

    def test_existing_base_is_reviewable_without_launching_or_saving(self):
        self.lookup.return_value = {"items": [image()]}
        with patch("coding_agent.microvm_config.save_profile") as save:
            result = discover_deployment("", REGION, "cipher-python")
        self.assertEqual(result, {"account": ACCOUNT, "data": {
            "region": REGION, "profile": "", "override": "",
            "pins": {"single": {"image": image()["imageArn"], "version": "1.0"}},
        }})
        self.session.assert_called_once_with(profile_name=None, region_name=REGION)
        self.assertEqual(self.sts.method_calls, [call.get_caller_identity()])
        self.assertEqual(self.images.method_calls, [call.list_microvm_images(nameFilter="cipher-microvm", maxResults=50)])
        save.assert_not_called()

    def test_an_empty_successful_search_is_the_only_create_signal(self):
        self.lookup.return_value = {"items": [image("-backup"), image("-python-copy"), image("-base")]}
        self.assertEqual(discover_deployment("team", REGION, "cipher-base"), {"account": ACCOUNT, "data": None})
        self.session.assert_called_once_with(profile_name="team", region_name=REGION)

    def test_pages_and_toolchains_are_combined_before_selecting_an_image(self):
        self.lookup.side_effect = [
            {"items": [image(), image("-web")], "nextToken": "second"},
            {"items": [dict(image("-python", "2.1"), state="UPDATED")]},
        ]
        data = discover_deployment("team", REGION, "cipher-python")["data"]
        self.assertEqual(self.lookup.call_args.kwargs["nextToken"], "second")
        self.assertEqual(data["profile"], "team")
        self.assertEqual(set(data["pins"]), {"cipher-base", "cipher-python", "cipher-web"})
        self.assertEqual(data["pins"]["cipher-python"]["version"], "2.1")
        self.assertEqual(data["override"], "")

    def test_prefer_fullstack_or_base_to_an_unrelated_toolchain(self):
        for images, override in (([image(), image("-web"), image("-fullstack")], ""),
                                 ([image(), image("-web")], "cipher-base")):
            with self.subTest(override=override):
                self.lookup.return_value = {"items": images}
                data = discover_deployment("", REGION, "cipher-go")["data"]
                self.assertEqual(data["override"], override)

    def test_an_incompatible_image_requires_explicit_selection(self):
        self.lookup.return_value = {"items": [image("-python")]}
        data = discover_deployment("", REGION, "cipher-go")["data"]
        self.assertEqual(set(data["pins"]), {"cipher-python"})
        self.assertEqual(data["override"], "")

    def test_invalid_or_incomplete_responses_do_not_suggest_new_infrastructure(self):
        for reply in ({}, {"items": None}, {"items": [{}]}, {"items": [], "nextToken": 4},
                      {"items": [{"name": "other"}]},
                      {"items": [image(), image()]}, {"items": [dict(image(), state="CREATING")]},
                      {"items": [image(version=None)]}, {"items": [image(version="latest")]}):
            self.lookup.return_value = reply
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                discover_deployment("", REGION, "cipher-go")
        self.lookup.return_value = {"items": [], "nextToken": "same"}
        self.lookup.reset_mock()
        with self.assertRaises(ValueError):
            discover_deployment("", REGION, "cipher-go")
        self.assertLessEqual(self.lookup.call_count, 20)

    def test_pagination_stops_without_returning_partial_results(self):
        self.lookup.side_effect = [{"items": [image()] if i == 0 else [], "nextToken": str(i)} for i in range(30)]
        with self.assertRaisesRegex(ValueError, "Too many"):
            discover_deployment("", REGION, "cipher-base")
        self.assertEqual(self.lookup.call_count, 20)

    def test_wrong_account_region_and_name_cannot_be_selected(self):
        for before, after in ((ACCOUNT, "999999999999"), (REGION, "us-west-2"),
                              ("cipher-microvm", "other"), (":lambda:", ":s3:"), (":aws:", ":aws-cn:")):
            bad = dict(image(), imageArn=image()["imageArn"].replace(before, after))
            self.lookup.return_value = {"items": [bad]}
            with self.subTest(before=before), self.assertRaises(ValueError):
                discover_deployment("", REGION, "cipher-go")
        self.sts.get_caller_identity.return_value = {"Account": "bad"}
        self.lookup.reset_mock()
        with self.assertRaises(ValueError):
            discover_deployment("", REGION, "cipher-go")
        self.lookup.assert_not_called()

    def test_credentials_permissions_and_transport_errors_are_sanitized(self):
        for error in (NoCredentialsError(), ProfileNotFound(profile="PRIVATE"),
                      EndpointConnectionError(endpoint_url="PRIVATE"), RuntimeError("PRIVATE"),
                      ClientError({"Error": {"Code": "AccessDenied", "Message": "PRIVATE"}}, "ListMicrovmImages")):
            self.lookup.side_effect = error
            with self.subTest(error=type(error).__name__), self.assertRaises(ValueError) as raised:
                discover_deployment("team", REGION, "cipher-python")
            self.assertNotIn("PRIVATE", str(raised.exception))
        self.assertIn("ListMicrovmImages", str(raised.exception))

    def test_invalid_target_rejected_before_aws_calls(self):
        for profile, region in (("user\n", REGION), ("", "")):
            with self.assertRaises(ValueError):
                discover_deployment(profile, region, "cipher-go")
        self.session.assert_not_called()
