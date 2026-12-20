"""Approve package reads by ecosystem. Checkout settings never grant network access."""

import os
import pwd
import re
import stat
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

PUBLIC = {
    "registry.npmjs.org": "npm",
    "pypi.org": "pypi",
    "files.pythonhosted.org": "pypi",
    "index.crates.io": "crates",
    "static.crates.io": "crates",
    "crates.io": "crates",
    "proxy.golang.org": "go",
}
_NAME = r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*"
_VERSION = r"[0-9][a-zA-Z0-9.+_-]*"
_GO_MODULE = r"[a-zA-Z0-9!_~-][a-zA-Z0-9._!~-]*"
_PATHS = {
    "npm": rf"/(?:@{_NAME}(?:/|%2[fF]))?{_NAME}(?:/-/{_NAME}\.tgz|/{_VERSION})?",
    "pypi": (
        rf"/(?:simple/{_NAME}/?|pypi/{_NAME}(?:/{_VERSION})?/json|"
        r"packages/(?:[a-fA-F0-9]+/){3}[a-zA-Z0-9_.+-]+\.(?:whl(?:\.metadata)?|tar\.gz|zip))"
    ),
    "crates": (
        rf"/(?:config\.json|(?:[12]|3/\w|[\w-]{{2}}/[\w-]{{2}})/{_NAME}|"
        rf"crates/{_NAME}/{_NAME}\.crate|api/v1/crates/{_NAME}/{_VERSION}/download)"
    ),
    "go": (
        rf"/(?:{_GO_MODULE}/)+(?:@latest|@v/(?:list|v{_VERSION}\.(?:mod|zip|info)))"
        rf"|/sumdb/sum\.golang\.org/(?:supported|lookup/(?:{_GO_MODULE}/)*{_GO_MODULE}@v{_VERSION}"
        r"|tile/8/(?:[0-9]+|data)/(?:x[0-9]{3}/)*[0-9]{3}(?:\.p/[0-9]+)?)"
    ),
}


def _origin(url: str) -> str:
    parts = urlsplit(url)
    if (not url.isascii() or not url.isprintable() or parts.scheme != "https"
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", parts.netloc)
            or "?" in url or "#" in url or "\\" in url):
        raise ValueError("Expected a public HTTPS registry without credentials, parameters or port.")
    return parts.netloc


def personal_registries(workspace: Path, *, home: Path | None = None) -> dict[str, str]:
    """Read private registry settings once, outside the workspace, using the OS home."""
    home = home or Path(pwd.getpwuid(os.getuid()).pw_dir)
    path = home / ".config/cipher/registries.toml"
    origins = PUBLIC.copy()
    if path.is_relative_to(workspace.resolve()):
        return origins
    try:
        if path.resolve() != path:
            raise ValueError("Registry settings cannot use symlinks.")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return origins
    except OSError as exc:
        raise ValueError("Cannot open personal registry settings.") from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or info.st_size > 65536 or info.st_nlink != 1):
            raise ValueError("Keep registries.toml private to the current account (mode 0600).")
        settings = tomllib.load(stream)
    registries = settings.get("registries")
    if not isinstance(registries, dict) or not registries.keys() <= _PATHS.keys():
        raise ValueError("Use [registries] with npm, pypi, crates or go arrays.")
    for kind, urls in registries.items():
        if not isinstance(urls, list):
            raise ValueError("Provide an array of HTTPS origins for each registry.")
        for url in urls:
            if not isinstance(url, str) or urlsplit(url).path not in ("", "/"):
                raise ValueError("Provide HTTPS origins without paths.")
            if origins.setdefault(_origin(url), kind) != kind:
                raise ValueError("A registry can serve only one ecosystem.")
    return origins


def package_kind(origins: dict[str, str], url: str) -> str:
    kind = origins.get(_origin(url))
    if not kind or not re.fullmatch(_PATHS[kind], urlsplit(url).path, re.ASCII):
        raise ValueError("This resource requires separate internet approval.")
    return kind
