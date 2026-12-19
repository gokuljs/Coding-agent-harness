import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from coding_agent.feedback.providers.destinations import Destinations
from coding_agent.feedback.providers.http import fetch


class DestinationTests(unittest.TestCase):
    def test_only_loopback_is_allowed_without_approval(self):
        destinations = Destinations()
        for url in ("http://localhost:9000", "https://127.0.0.1", "http://[::1]/api"):
            destinations.check(url)
        for url in ("https://example.org", "file:///etc/hosts", "http://localhost.example",
                    "http://user:password@localhost/", "http://127.0.0.1\\@example.org/", "http://127.0.0.1:0"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                destinations.check(url)

    def test_approval_is_for_an_exact_origin_and_cannot_grant_the_guest_control_port(self):
        policy = Destinations(("https://example.org:443/auth",), guest=True)
        policy.check("https://example.org/foo")
        for url in ("http://example.org", "https://example.org:8443", "http://localhost:8080",
                    "https://example.org.evil.test/", "https://sub.example.org/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                policy.check(url)
        with self.assertRaises(ValueError):
            Destinations(("http://example.org:8080",), guest=True)

    def test_follows_local_redirect_but_never_contacts_an_unapproved_destination(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                if self.path == "/data":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"response")
                else:
                    self.send_response(302)
                    self.send_header("Location", {
                        "/redirect": "/data", "/outside": "http://example.org/leak", "/loop": "/loop",
                    }[self.path])
                    self.end_headers()

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                policy = Destinations((url,))
                status, body, truncated = fetch(url + "/redirect", policy)
                self.assertEqual((status, body, truncated), (200, b"response", False))
                with self.assertRaisesRegex(ValueError, "approved"):
                    fetch(url + "/outside", policy)
                self.assertEqual(seen, ["/redirect", "/data", "/outside"])
                with self.assertRaisesRegex(ValueError, "redirect"):
                    fetch(url + "/loop", policy)
                self.assertLess(len(seen), 10)
            finally:
                server.shutdown()
                thread.join()
