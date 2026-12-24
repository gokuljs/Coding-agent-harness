"""Bind checks to an approved process in the same workspace as the edit."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns
from uuid import uuid4

from ..local_actions import _blocking
from ..microvm_workspace import decode_manifest, exportable, path_parts
from ..sandbox_status import checking_sandbox, sandbox_status
from ..tools import _ProcessOutput, _capture
from .changes import Snapshot
from .discovery import IGNORED
from .engine import FeedbackEngine
from .local_checks import LocalChecks
from .permissions import VerificationCommand
from .providers import ProviderSet


class VerificationSession:
    """The scheduler serializes launches so only one approval can be pending."""

    def __init__(self, engine: FeedbackEngine, approve, remote=None, *, dependencies=None):
        self.engine = engine
        self.approve = approve
        self.remote = remote
        self.observed_files: list[dict] | None = None
        self.dependencies = dependencies
        self.mirror = None
        if remote is not None:
            self.mirror = TemporaryDirectory(prefix="cipher-source-")
            engine.root = Path(self.mirror.name).resolve() / "workspace"
            engine.root.mkdir()
            engine.refresh = self.refresh
        self.root = engine.root
        self.workspace = self.root
        self.manager = remote.processes if remote else None
        self.provider = ProviderSet(self.root, self, self.authorize, self.execute,
                                    effective_root=self.manager.root if remote else self.root)
        self.guard_launch = None
        self.isolated = False
        self._pending = None
        engine.providers.append(self.provider)

    def _materialize(self, files) -> Snapshot:
        # Only source data enters this private directory. No guest executable
        # or symlink is installed or invoked on the host.
        import shutil

        entries = decode_manifest([f for f in files if exportable(path_parts(f["path"]))])
        shutil.rmtree(self.root)
        self.root.mkdir(mode=0o700)
        observed: Snapshot = {}
        for path, entry in entries.items():
            if not IGNORED.intersection(Path(path).parts[:-1]):
                observed[path] = entry.mode, hashlib.sha256(entry.data).digest()
            if entry.kind == "file":
                destination = self.root / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(entry.data)
        return observed

    async def refresh(self) -> Snapshot:
        files = await self.remote.snapshot_files()
        observed = await asyncio.to_thread(self._materialize, files)
        self.observed_files = files
        return observed

    async def query(self, arguments):
        if self.remote:
            await self.refresh()
        return await self.provider.query(**arguments)

    def _relative(self, definitions):
        return [str(path.relative_to(self.root)) for path in definitions]

    async def _resolve(self, argv, cwd, definitions):
        if self.remote:
            directory = cwd.relative_to(self.root)
            digest = await self.manager.fingerprint(argv, directory, self._relative(definitions))
            return VerificationCommand(
                str(self.remote.root), tuple(argv), str(self.manager.root / directory), "microvm",
                f"{self.remote.image}@{self.remote.version}", digest,
            )
        if self.manager:
            argv = self.manager.resolve(argv)
        packages = self.dependencies.installed_paths() if self.dependencies else {}
        return await asyncio.to_thread(VerificationCommand.local, self.root, argv, cwd, definitions,
                                       packages=packages, workspace=self.workspace)

    async def authorize(self, argv, cwd, definitions) -> str | None:
        self._pending = None
        self.guard_launch = None
        if not self.remote:
            # A language server can keep writing after it replies. Give the next
            # check a fresh private tree and terminate the previous process.
            await self.end_task()
            with checking_sandbox(self):
                self.manager = LocalChecks(self.root, dependencies=self.dependencies)
                await _blocking(self.manager.sandbox.verify)
            self.provider.effective_root = self.manager.root
            self.isolated = True
            packages = self.dependencies.installed_paths() if self.dependencies else {}
            await _blocking(self.manager.locate, argv[0], cwd, packages)
        approved = None

        async def resolve():
            nonlocal approved
            approved = await self._resolve(argv, cwd, definitions)
            return approved

        if not await self.approve(resolve) or approved is None:
            return None
        self._pending = approved, definitions, self.guard_launch
        return approved.fingerprint

    async def start(self, key, argv, cwd):
        if self._pending is None:
            raise PermissionError("Verification requires approval.")
        approved, definitions, guard = self._pending
        self._pending = None
        if self.remote:
            # LSP uses guest absolute paths. Short checks use the discovery mirror.
            if cwd.is_relative_to(self.manager.root):
                cwd = self.root / cwd.relative_to(self.manager.root)
            if approved != await self._resolve(argv, cwd, definitions):
                raise PermissionError("The approved guest command changed before execution.")
            return await self.manager.start(
                key, argv, cwd.relative_to(self.root), digest=approved.definition_digest,
                definitions=self._relative(definitions),
            )
        if cwd.is_relative_to(self.manager.root):
            cwd = self.root / cwd.relative_to(self.manager.root)
        await _blocking(self.manager.work.prepare)
        if approved != await self._resolve(argv, cwd, definitions):
            raise PermissionError("The approved command changed before execution.")
        if guard:
            guard()
        return await self.manager.start(key, argv, cwd.relative_to(self.root))

    async def stop(self, key):
        await self.manager.stop(key)

    async def execute(self, argv, cwd) -> _ProcessOutput:
        key = uuid4().hex
        started = monotonic_ns()
        child = await self.start(key, argv, cwd)
        truncated = timed_out = False
        stdout, stderr = bytearray(), bytearray()

        async def drain(stream, buffer):
            nonlocal truncated
            while chunk := await stream.read(8192):
                truncated |= _capture(buffer, chunk, prefix_only=False)

        try:
            async with asyncio.timeout(120):
                if self.remote:
                    await child.request("eof")
                else:
                    child.stdin.close()
                async with asyncio.TaskGroup() as group:
                    group.create_task(drain(child.stdout, stdout))
                    group.create_task(drain(child.stderr, stderr))
                    group.create_task(child.wait())
        except TimeoutError:
            timed_out = True
        finally:
            await self.stop(key)
        # The OS launcher itself can start even when the checker cannot,
        # for example if a copied script's interpreter is outside the sandbox.
        if not self.remote and child.returncode and not timed_out and not stdout:
            executable = self.manager.resolve(argv)[0]
            message = stderr.decode("utf-8", "replace").strip()
            if "\n" not in message and message.startswith((
                f"sandbox-exec: execvp() of '{executable}' failed:",
                f"bwrap: execvp {executable}:",
            )):
                raise FileNotFoundError("Verification executable unavailable.")
        return _ProcessOutput(
            stdout.decode("utf-8", "replace"), child.returncode, truncated, timed_out,
            stderr.decode("utf-8", "replace"), (monotonic_ns() - started) // 1_000_000,
        )

    async def end_task(self):
        sandbox_status(self, "pending")
        self._pending = self.guard_launch = None
        self.isolated = False
        try:
            await self.provider.close()
        finally:
            if not self.remote and self.manager:
                await self.manager.close()
                self.manager = None

    async def close(self):
        try:
            await self.end_task()
        finally:
            if self.mirror:
                self.mirror.cleanup()
