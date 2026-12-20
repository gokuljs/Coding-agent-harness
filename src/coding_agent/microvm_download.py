"""A read-only package mirror. Only the listening socket belongs to the task network."""

import json
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin, urlsplit

from .feedback.providers.http import public_client
from .microvm_registry import package_kind

MAX_DOWNLOAD = 64 * 1024 * 1024


class PackageMirror:
    def __init__(self, origins, port):
        self.origins = origins.copy()
        self.prefix = f"http://127.0.0.1:{port}/"

    def environment(self):
        npm = self.prefix + "registry.npmjs.org/"
        return {
            "CIPHER_PACKAGE_MIRROR": self.prefix,
            "npm_config_registry": npm, "npm_config_audit": "false",
            "npm_config_omit_lockfile_registry_resolved": "true",
            "BUN_CONFIG_REGISTRY": npm,
            "PIP_INDEX_URL": self.prefix + "pypi.org/simple/",
            "PIP_TRUSTED_HOST": "127.0.0.1",
            "GOPROXY": self.prefix + "proxy.golang.org",
        }

    def cargo_config(self):
        return (
            '[source.crates-io]\nreplace-with = "cipher"\n'
            f'[source.cipher]\nregistry = "sparse+{self.prefix}index.crates.io/"\n'
        )

    def download(self, path):
        if not path.startswith("/"):
            raise ValueError("Only relative mirror paths are supported.")
        url = "https://" + path[1:]
        kind = package_kind(self.origins, url)
        if path == "/index.crates.io/config.json":
            dl = self.prefix + "static.crates.io/crates/{crate}/{crate}-{version}.crate"
            return 200, "application/json", json.dumps({"dl": dl}).encode()

        for _ in range(5):
            if package_kind(self.origins, url) != kind:
                raise ValueError("A redirect changed the registry ecosystem.")
            parts = urlsplit(url)
            client = public_client("https", parts.hostname, 443, 20)
            try:
                # Never copy the guest's headers, credentials, cookies or request body.
                client.request("GET", parts.path)
                with client.getresponse() as response:
                    if response.status in (301, 302, 303, 307, 308):
                        url = urljoin(url, response.getheader("Location") or "")
                        continue
                    if response.status != 200:
                        return response.status, "text/plain", b"Registry request failed."
                    data = response.read(MAX_DOWNLOAD + 1)
                    if len(data) > MAX_DOWNLOAD:
                        raise ValueError("Package response exceeded the download limit.")
            finally:
                client.close()

            mime = "application/octet-stream"
            if kind == "npm" and "/-/" not in parts.path or (
                kind == "pypi" and parts.path.startswith(("/pypi/", "/simple/"))
            ):
                mime = "text/html" if parts.path.startswith("/simple/") else "application/json"
                for host, registry in self.origins.items():
                    if registry == kind:
                        data = data.replace(f"https://{host}/".encode(), f"{self.prefix}{host}/".encode())
            return 200, mime, data
        raise ValueError("Too many package redirects.")


class _Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            status, content_type, data = self.server.mirror.download(self.path)
        except ValueError:
            self.send_error(403, "Only approved registry downloads are available.")
            return
        except (OSError, HTTPException):
            self.send_error(502, "Registry unavailable.")
            return
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class PackageServer(HTTPServer):
    """Bind from inside the task namespace. Serve from the trusted runner thread."""

    request_queue_size = 32

    def __init__(self, origins):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.mirror = PackageMirror(origins, self.server_port)
