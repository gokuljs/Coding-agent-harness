"""Scope application requests to the destinations shown in their approval."""

from urllib.parse import urlsplit


class Destinations:
    def __init__(self, approved=(), *, guest=False):
        self.guest = guest
        self.origins = {self._origin(url) for url in approved}

    def _origin(self, url):
        if "\\" in url or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
            raise ValueError("Invalid destination.")
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.port == 0 or "%" in parsed.netloc):
            raise ValueError("Use an HTTP or HTTPS URL without credentials.")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        # Never trust the spelling of a hostname to exclude a local service.
        if self.guest and port == 8080:
            raise ValueError("Port 8080 is reserved for the guest runner.")
        return parsed.scheme, parsed.hostname, port

    def check(self, url):
        origin = self._origin(url)
        if self.origins:
            if origin in self.origins:
                return
        elif origin[1] in ("127.0.0.1", "::1", "localhost"):
            return
        raise ValueError("Destination is outside the approved origins.")
