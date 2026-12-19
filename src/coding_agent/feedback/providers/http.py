"""Direct HTTP requests that check every redirect and never inherit proxy settings."""

from http.client import HTTPConnection, HTTPSConnection
from time import monotonic
from urllib.parse import urljoin, urlsplit

from .destinations import Destinations

MAX_RESPONSE = 64 * 1024


def fetch(url: str, policy: Destinations) -> tuple[int, bytes, bool]:
    deadline = monotonic() + 10
    for _ in range(5):
        policy.check(url)
        parts = urlsplit(url)
        connection = HTTPSConnection if parts.scheme == "https" else HTTPConnection
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Request timed out.")
        client = connection(parts.hostname, parts.port, timeout=remaining)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            client.request("GET", path)
            with client.getresponse() as response:
                location = response.getheader("Location")
                if response.status in (301, 302, 303, 307, 308) and location:
                    url = urljoin(url, location)
                    continue
                body = response.read(MAX_RESPONSE + 1)
                return response.status, body[:MAX_RESPONSE], len(body) > MAX_RESPONSE
        finally:
            client.close()
    raise ValueError("Too many redirects.")
