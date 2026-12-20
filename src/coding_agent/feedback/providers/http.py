"""Direct HTTP requests that check every redirect and never inherit proxy settings."""

import asyncio
import ipaddress
import socket
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from time import monotonic
from typing import Literal
from urllib.parse import urljoin, urlsplit

from pydantic import Field

from ...tools import _Arguments
from .destinations import Destinations

MAX_RESPONSE = 64 * 1024
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def public_client(scheme, host, port, timeout):
    """Pin the socket to a public address, keeping the hostname for TLS and Host."""
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for *_, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_global or ip.is_multicast or (ip.version == 6 and ip.ipv4_mapped):
            raise ValueError("Only public internet addresses can be reached from the guest.")
    address = addresses[0][-1][0]
    connection = HTTPSConnection if scheme == "https" else HTTPConnection
    client = connection(host, port, timeout=timeout)
    client._create_connection = lambda target, *args: socket.create_connection((address, target[1]), *args)
    return client


class HttpRequest(_Arguments):
    url: str = Field(min_length=1, max_length=4096)
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"] = "GET"
    body: str | None = Field(default=None, max_length=32768)
    content_type: str = Field(default="application/json", pattern=r"^[a-zA-Z0-9.+/-]{1,128}$")
    expected_status: int = Field(default=200, ge=100, le=599)
    expected_text: str = Field(default="", max_length=2048)


def fetch(
    url: str, policy: Destinations, *, method="GET", body=None, content_type="application/json",
) -> tuple[int, bytes, bool]:
    deadline = monotonic() + 10
    for _ in range(5):
        policy.check(url)
        parts = urlsplit(url)
        connection = HTTPSConnection if parts.scheme == "https" else HTTPConnection
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Request timed out.")
        if policy.guest and parts.hostname not in LOOPBACK:
            client = public_client(parts.scheme, parts.hostname, parts.port, remaining)
        else:
            client = connection(parts.hostname, parts.port, timeout=remaining)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            headers = {"Content-Type": content_type} if body is not None else {}
            client.request(method, path, body=body, headers=headers)
            with client.getresponse() as response:
                location = response.getheader("Location")
                if response.status in (301, 302, 303, 307, 308) and location:
                    if method not in ("GET", "HEAD"):
                        raise ValueError("Approve the redirected request separately.")
                    url = urljoin(url, location)
                    continue
                data = bytearray()
                while len(data) <= MAX_RESPONSE:
                    chunk = response.read1(MAX_RESPONSE + 1 - len(data))
                    if not chunk:
                        break
                    if monotonic() >= deadline:
                        raise TimeoutError("Request timed out.")
                    data.extend(chunk)
                return response.status, bytes(data[:MAX_RESPONSE]), len(data) > MAX_RESPONSE
        finally:
            client.close()
    raise ValueError("Too many redirects.")


async def verify(request: HttpRequest, policy: Destinations, redact):
    start = monotonic()
    try:
        async with asyncio.timeout(12):
            code, data, truncated = await asyncio.to_thread(
                fetch, request.url, policy, method=request.method,
                body=request.body.encode() if request.body is not None else None,
                content_type=request.content_type,
            )
    except (HTTPException, OSError, ValueError) as exc:
        return {"status": "unavailable", "reason": redact(str(exc))[:512]}
    text = data.decode("utf8", "replace")
    status = "passed"
    if code != request.expected_status:
        status = "failed"
    elif request.expected_text not in text:
        status = "unknown" if truncated else "failed"
    return dict(
        status=status, http_status=code, duration_ms=int((monotonic() - start) * 1000),
        truncated=truncated, excerpt=redact(text)[:2048],
    )
