"""Manage long-lived child processes independently of one-shot Bash calls."""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from pwd import struct_passwd


def guest_environment(home: str, user: str) -> dict[str, str]:
    cache = f"{home}/.cache/cipher"
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": home,
        "USER": user, "LOGNAME": user, "LANG": "C.UTF-8",
        "CARGO_TARGET_DIR": f"{cache}/cargo-target", "RUFF_CACHE_DIR": f"{cache}/ruff",
        "PYTHONPYCACHEPREFIX": f"{cache}/python", "PYTEST_ADDOPTS": f"-o cache_dir={cache}/pytest",
    }


class ProcessManager:
    """One per session. Only callers that have checked approval may start a child."""

    def __init__(self, root: Path, *, account: struct_passwd | None = None):
        self.root = root.resolve(strict=True)
        self.account = account
        self._children = {}
        self._lock = asyncio.Lock()
        self._closed = False

    def _options(self) -> dict:
        if self.account:
            user = self.account
            return dict(user=user.pw_uid, group=user.pw_gid, extra_groups=[],
                        env=guest_environment(user.pw_dir, user.pw_name))
        names = (
            "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR",
            "VIRTUAL_ENV", "GOROOT", "GOPATH", "CARGO_HOME", "RUSTUP_HOME", "SDKROOT",
        )
        env = {key: os.environ[key] for key in names if key in os.environ}
        env["PATH"] = os.pathsep.join(path for path in os.get_exec_path() if os.path.isabs(path))
        return {"env": env}

    def _launch(self, argv: Sequence[str], directory: Path) -> tuple[Sequence[str], Path, dict]:
        """Resolve the final executable, working directory and privileges at launch."""
        return argv, directory, self._options()

    async def start(
        self, key: str, argv: Sequence[str], cwd: Path | None = None, *, terminal_fd: int | None = None,
    ) -> asyncio.subprocess.Process:
        directory = (self.root / (cwd or ".")).resolve(strict=True)
        if not directory.is_relative_to(self.root) or not directory.is_dir():
            raise ValueError("Process directory must be inside the workspace.")
        command = tuple(argv)
        if not command or not command[0]:
            raise ValueError("A command is required.")
        async with self._lock:
            if self._closed:
                raise RuntimeError("The process session has closed.")
            if key in self._children:
                previous, path, child = self._children[key]
                if previous != command or path != directory:
                    raise ValueError("That process ID belongs to another command.")
                return child
            if len(self._children) >= 32:
                raise ValueError("Stop an existing process before starting another.")
            launch, launch_dir, options = self._launch(command, directory)
            if terminal_fd is not None:
                options["env"]["TERM"] = "xterm-256color"
            stream = terminal_fd if terminal_fd is not None else asyncio.subprocess.PIPE
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                *launch, cwd=launch_dir, **options, start_new_session=True,
                stdin=stream, stdout=stream, stderr=stream,
            ))
            try:
                child = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                with suppress(OSError):
                    await self._terminate(await spawn)
                raise
            self._children[key] = command, directory, child
            return child

    @staticmethod
    async def _terminate(child: asyncio.subprocess.Process) -> None:
        # The leader may have exited while a grandchild still holds the pipes.
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        if child.stdin:
            child.stdin.close()
        # A full unread pipe can keep asyncio's wait() pending after exit.
        async def drain(stream):
            if stream:
                with suppress(RuntimeError):
                    while await stream.read(65536):
                        pass

        with suppress(TimeoutError):
            async with asyncio.timeout(2):
                await asyncio.gather(drain(child.stdout), drain(child.stderr), child.wait())

    async def stop(self, key: str) -> None:
        async with self._lock:
            entry = self._children.pop(key, None)
            if entry:
                await self._terminate(entry[2])

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            await asyncio.gather(*(self._terminate(child) for _, _, child in self._children.values()))
            self._children.clear()
