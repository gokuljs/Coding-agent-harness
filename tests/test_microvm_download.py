"""Offline checks of the MicroVM package broker. All upstream responses are fixtures."""

import socket
import unittest
from unittest.mock import Mock, patch

from coding_agent.feedback.providers import http
from coding_agent.feedback.providers.destinations import Destinations


class PublicDestinationTests(unittest.TestCase):
    def test_reject_non_public_resolution_including_mixed_answers(self):
        for address in ("127.0.0.1", "169.254.169.254", "192.168.1.1", "::1", "::ffff:10.0.0.1", "ff02::1"):
            with self.subTest(address=address), patch.object(socket, "getaddrinfo") as lookup, \
                    patch.object(socket, "create_connection") as connect:
                lookup.return_value = [(None, None, None, "", (ip, 443)) for ip in ("1.1.1.1", address)]
                url = "https://registry.example/library"
                with self.assertRaisesRegex(ValueError, "public"):
                    http.fetch(url, Destinations([url], guest=True))
                connect.assert_not_called()

    def test_pin_address_without_changing_tls_hostname(self):
        with patch.object(socket, "getaddrinfo", return_value=[(None, None, None, "", ("1.1.1.1", 443))]), \
                patch.object(socket, "create_connection") as connect:
            client = http.public_client("https", "registry.example", 443, 10)
            self.addCleanup(client.close)
            with patch.object(client._context, "wrap_socket", return_value=Mock()) as tls:
                client.connect()
                self.assertEqual(connect.call_args.args[0], ("1.1.1.1", 443))
                self.assertEqual(tls.call_args.kwargs["server_hostname"], "registry.example")


class PackageTests(unittest.TestCase):
    def setUp(self):
        from coding_agent.microvm_download import PackageMirror
        from coding_agent.microvm_registry import PUBLIC
        self.mirror = PackageMirror(PUBLIC, 3210)
        self.prefix = b"http://127.0.0.1:3210/"
        upstream = patch("coding_agent.microvm_download.public_client")
        self.client = upstream.start()
        self.addCleanup(upstream.stop)
        self.response = self.client.return_value.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.getheader.return_value = "text/plain"

    def test_rewrite_only_registry_metadata_and_never_archives(self):
        for path, body in (
            ("/registry.npmjs.org/pkg", b"https://registry.npmjs.org/pkg/-/pkg-1.0.tgz"),
            ("/pypi.org/simple/pkg/", b"https://files.pythonhosted.org/packages/aa/00/121/pkg.whl"),
        ):
            self.response.read.return_value = body
            status, _, data = self.mirror.download(path)
            self.assertEqual(status, 200)
            self.assertEqual(data, body.replace(b"https://", self.prefix))
        for archive in ("/registry.npmjs.org/pkg/-/pkg-1.0.tgz",
                        "/files.pythonhosted.org/packages/aa/00/121/pkg.whl",
                        "/static.crates.io/crates/pkg/pkg-1.0.crate",
                        "/proxy.golang.org/pkg/@v/v1.0.0.zip"):
            self.assertEqual(self.mirror.download(archive)[2], body)

    def test_only_approved_urls_can_trigger_connections_even_on_redirect(self):
        for path in ("//evil.example/pkg", "/registry.npmjs.org/-/login", "/pypi.org/simple/pkg/?query",
                     "/registry.npmjs.org/pkg#abc", "/https://registry.npmjs.org/pkg"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.mirror.download(path)
        self.client.assert_not_called()
        self.response.status = 302
        self.response.getheader.return_value = "https://other.example/pkg"
        with self.assertRaises(ValueError):
            self.mirror.download("/registry.npmjs.org/pkg")
        self.client.assert_called_once_with("https", "registry.npmjs.org", 443, 20)
        self.client.return_value.request.assert_called_once_with("GET", "/pkg")

    def test_manager_environment_points_to_loopback_only(self):
        env = self.mirror.environment()
        for key in ("npm_config_registry", "PIP_INDEX_URL", "GOPROXY", "BUN_CONFIG_REGISTRY"):
            self.assertTrue(env[key].startswith(self.prefix.decode()))
        self.assertIn(self.prefix, self.mirror.download("/index.crates.io/config.json")[2])
        self.assertNotIn("GOSUMDB", env)
