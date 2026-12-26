"""The runner's session loop outlives individual HTTP requests."""

import asyncio
import base64
import concurrent.futures
import os
import subprocess
import threading
from pathlib import Path

from ...microvm_download import PackageServer
from ...microvm_isolation import Isolation
from ..permissions import VerificationCommand
from .processes import ProcessManager


class GuestProcesses(ProcessManager):
    def __init__(self, root, guard):
        self.guard = guard
        super().__init__(root, account=guard.account if guard else None)

    def _launch(self, argv, directory):
        if self.guard is None:  # The in-process offline evaluation has no guest account.
            return super()._launch(argv, directory)
        return self.guard.launch(argv, directory)


class GuestSession:
    def __init__(self, root, account, registries=None):
        self.guard = Isolation(root, account) if account else None
        self.manager = GuestProcesses(root, self.guard)
        self.runtime_manager = GuestProcesses(root, self.guard)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.children = {}
        self.kept = {}
        self.server = None
        if self.guard:
            try:
                self.server = self.run(self._isolate(registries or {}))
            except (OSError, subprocess.SubprocessError):
                # Only expose a fixed stage, never subprocess output or private paths.
                if self.guard.ready:
                    self.guard.failure_stage = "workspace"
                self.guard.ready = False
            else:
                # Serve the guest-only socket from the runner's original network.
                threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def isolated(self):
        return self.guard is not None and self.guard.ready

    async def _isolate(self, registries):
        # Every launch, readiness check and local HTTP probe runs on this thread.
        self.guard.verify()
        user = self.guard.account
        root = self.manager.root
        if (root / "package.json").is_file():
            (root / "node_modules").mkdir()
            os.chown(root / "node_modules", user.pw_uid, user.pw_gid)
        cargo = Path(user.pw_dir) / ".cargo"
        cargo.mkdir(exist_ok=True)
        os.chown(cargo, user.pw_uid, user.pw_gid)
        server = PackageServer(registries)
        try:
            with (cargo / "config.toml").open("x") as config:
                config.write(server.mirror.cargo_config())
            self.guard.environment.update(server.mirror.environment())
        except BaseException:
            server.server_close()
            raise
        return server

    async def end_task(self, runtime, keep):
        for key, instance in list(runtime.services.items()):
            if key in keep:
                self.kept[key] = instance
            elif self.kept.get(key) is not instance:
                await runtime._stop(key)
        self.kept = {key: value for key, value in self.kept.items() if runtime.services.get(key) is value}
        for key in list(runtime.terminals):
            await runtime.terminals.pop(key).close()
        for key in list(self.children):
            await self.manager.stop(key)
            self.children.pop(key, None)

    def run(self, coroutine):
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()
        except concurrent.futures.CancelledError:
            raise asyncio.CancelledError from None

    async def process(self, body):
        """Internal transport for approved language servers. Never a model tool."""
        key = body.get("id")
        action = body.get("action")
        if not isinstance(key, str) or not 1 <= len(key) <= 512:
            raise ValueError("Invalid process ID.")
        if action in ("start", "fingerprint"):
            args = body.get("argv")
            cwd = body.get("cwd")
            if (not isinstance(args, list) or not all(isinstance(s, str) for s in args)
                    or not isinstance(cwd, str)):
                raise ValueError("Invalid process arguments.")
            try:
                root = self.manager.root
                if action == "fingerprint" or "digest" in body:
                    paths = [root / item for item in body["definitions"]]
                    if any(not path.resolve().is_relative_to(root) for path in paths):
                        raise ValueError("Definition outside the guest workspace.")
                    command = await asyncio.to_thread(
                        VerificationCommand.local, root, args, root / cwd, paths,
                        search_path=self.manager._options()["env"]["PATH"],
                    )
                    if action == "fingerprint":
                        return {"digest": command.definition_digest}
                    if body["digest"] != command.definition_digest:
                        raise ValueError("Guest command changed before launch.")
                child = await self.manager.start(key, args, root / cwd)
            except FileNotFoundError:
                return {"unavailable": True}
            self.children[key] = child
            return {"pid": child.pid, "returncode": child.returncode}
        if action == "stop":
            await self.manager.stop(key)
            self.children.pop(key, None)
            return {}
        child = self.children.get(key)
        if child is None:
            raise ValueError("No matching process in this session.")
        if action == "eof":
            child.stdin.close()
        elif action == "write" and isinstance(body.get("data"), str):
            child.stdin.write(base64.b64decode(body["data"], validate=True))
            async with asyncio.timeout(5):
                await child.stdin.drain()
        elif action == "read" and body.get("stream") in ("stdout", "stderr"):
            reader = getattr(child, body["stream"])
            try:
                async with asyncio.timeout(2):
                    chunk = await reader.read(65536)
            except TimeoutError:
                return {"pending": True}
            return {"data": base64.b64encode(chunk).decode(), "returncode": child.returncode}
        elif action != "status":
            raise ValueError("Invalid process operation.")
        return {"returncode": child.returncode}

    def close(self):
        if self.thread.is_alive():
            self.run(self.manager.close())
            self.run(self.runtime_manager.close())
            if self.server:
                self.server.shutdown()
                self.server.server_close()
            self.run(self.loop.shutdown_default_executor())
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
            self.loop.close()
