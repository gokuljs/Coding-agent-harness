"""The runner's session loop outlives individual HTTP requests."""

import asyncio
import base64
import concurrent.futures
import threading

from ..permissions import VerificationCommand
from .processes import ProcessManager


class GuestSession:
    def __init__(self, root, account):
        self.manager = ProcessManager(root, account=account)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.children = {}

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
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
            self.loop.close()
