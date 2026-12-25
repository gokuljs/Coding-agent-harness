"""Persist an explicit upload decision outside the project and its worktrees."""

import asyncio
import fcntl
import hashlib
import json
import os
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .settings import config_dir


class UploadDenied(PermissionError):
    """An upload needs a fresh decision in the terminal."""


def _identity(root: Path):
    info = root.stat()
    if root.resolve() != root or not stat.S_ISDIR(info.st_mode):
        raise UploadDenied("The project moved. Reopen it before using /sandbox.")
    return info.st_dev, info.st_ino


class UploadAccess:
    """Share a decision only through the original path validated by the session manager."""

    def __init__(self, project: Path, workspace: Path, destination: str):
        self.project, self.workspace = project, workspace
        self.identities = _identity(project), _identity(workspace)
        self.destination = destination
        folder = config_dir(project)
        if folder.is_relative_to(workspace):
            raise UploadDenied("Keep upload permissions outside the workspace.")
        key = hashlib.sha256(os.fsencode(project) + str(self.identities[0]).encode()).hexdigest()
        self.path = folder / f"uploads-{key}.json"

    def _read(self):
        if self.identities != (_identity(self.project), _identity(self.workspace)):
            raise UploadDenied("The project changed. Reopen it before using /sandbox.")
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {}
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_size > 16384):
                raise UploadDenied("Keep the project upload decision private.")
            data = json.load(stream)
            if not isinstance(data, dict):
                raise UploadDenied("Could not read the project upload decision.")
            return data

    @property
    def allowed(self):
        state = self._read()
        return state.get("allowed") is True and state.get("destination") == self.destination

    def set_allowed(self, allowed: bool, *, expected: dict | None = None):
        # Revocation must work while an approval prompt is waiting for input.
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = self._read()
            if expected is not None and current != expected:
                raise UploadDenied("Project permission changed. Check /sandbox before retrying.")
            with NamedTemporaryFile(dir=self.path.parent, mode="w", delete=False) as stream:
                try:
                    json.dump({"destination": self.destination, "allowed": allowed, "id": uuid4().hex}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(stream.name, self.path)
                finally:
                    Path(stream.name).unlink(missing_ok=True)
        finally:
            os.close(fd)

    def check(self):
        if not self.allowed:
            raise UploadDenied("Project uploads to AWS are off. Review permissions in /sandbox.")

    async def authorize(self, request):
        if request is None or self.allowed:
            self.check()
            return
        # Waiting for the other worker must leave this session responsive to cancellation.
        fd = os.open(self.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            previous = self._read()
            if previous.get("allowed") is not False and previous.get("destination") != self.destination:
                decision = await request(
                    "upload_project",
                    f"Send filtered project files to AWS?\nProject: {self.project}\n"
                    f"Destination: {self.destination}\nThis includes non-ignored new files and future sessions "
                    "in this project's linked worktrees. AWS charges may apply. Revoke future uploads in /sandbox. "
                    "Files already sent cannot be recalled.",
                    tool_call_id=uuid4().hex,
                )
                if decision in ("approved", "denied"):
                    self.set_allowed(decision == "approved", expected=previous)
            self.check()
        finally:
            os.close(fd)
