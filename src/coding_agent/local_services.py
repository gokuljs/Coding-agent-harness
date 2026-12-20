"""Run each Local server and terminal in its own disposable workspace."""

import asyncio
import socket
import sys
from contextlib import ExitStack
from pathlib import Path

from .feedback.execution.processes import ProcessManager
from .feedback.providers.runtime import RuntimeTools, Service
from .feedback.providers.terminal import TerminalRequest, _ATTACH
from .native_sandbox import NativeSandbox
from .sandbox_status import checking_sandbox, sandbox_status
from .task_workspace import TaskWorkspace
from .tools import PreparedTool, WorkspaceToolError


# Runs *inside* bubblewrap. Neither the server nor its children inherit any host
# network sockets. The only link is a Unix socket in the private sandbox home.
_FORWARD = """
import socket, subprocess, sys, threading, time

target = ('127.0.0.1', int(sys.argv[2]))
def copy(source, destination):
    try:
        while data := source.recv(65536):
            destination.sendall(data)
        destination.shutdown(socket.SHUT_WR)
    except OSError:
        pass

def serve():
    while True:
        try:
            socket.create_connection(target).close()
            break
        except OSError:
            time.sleep(.05)
    while True:
        peer = socket.socket(socket.AF_UNIX)
        peer.connect(sys.argv[1])
        if not peer.recv(1):
            return
        local = socket.create_connection(target)
        for pair in ((peer, local), (local, peer)):
            threading.Thread(target=copy, args=pair, daemon=True).start()
        del peer, local, pair

process = subprocess.Popen(sys.argv[3:])
threading.Thread(target=serve, daemon=True).start()
sys.exit(process.wait())
"""


class _Preview:
    """Bind only a host loopback port. A guest may never choose a host destination."""

    def __init__(self, port):
        self.listener = socket.socket()
        self.listener.setblocking(False)
        self.listener.bind(("127.0.0.1", port))
        self.server = None
        self.clients = set()
        self.lock = asyncio.Lock()

    async def open(self, address):
        self.server = await asyncio.start_unix_server(self._forward, path=address)

    async def _forward(self, reader, writer):
        async def copy(source, destination):
            while data := await source.read(65536):
                destination.write(data)
                await destination.drain()
            destination.write_eof()

        task = asyncio.current_task()
        self.clients.add(task)
        client = None
        try:
            async with self.lock:
                # The guest connects only after its own loopback port is ready.
                self.listener.listen()
                sock, _ = await asyncio.get_running_loop().sock_accept(self.listener)
            incoming, client = await asyncio.open_connection(sock=sock)
            writer.write(b"1")
            await asyncio.gather(copy(incoming, writer), copy(reader, client))
        except OSError:
            pass
        finally:
            if client:
                client.close()
            writer.close()
            self.clients.discard(task)

    async def close(self):
        if self.server:
            self.server.close()
            for client in self.clients:
                client.cancel()
            await asyncio.gather(*self.clients, return_exceptions=True)
            await self.server.wait_closed()
        self.listener.close()


class _ServiceProcesses(ProcessManager):
    def __init__(self, root: Path, port: int | None, *, dependencies):
        super().__init__(root)
        self.dependencies = dependencies
        self.port = port
        self.resources = ExitStack()
        self.preview = None
        self.terminal = False

    def _isolate(self):
        workspace = TaskWorkspace(self.root, dependencies=self.dependencies)
        self.resources.callback(workspace.close)
        self.sandbox = NativeSandbox(workspace.prepare())
        self.resources.callback(self.sandbox.close)
        self.sandbox.verify()

    async def isolate(self):
        setup = asyncio.create_task(asyncio.to_thread(self._isolate))
        try:
            await asyncio.shield(setup)
        except asyncio.CancelledError:
            # Finish creating the copy before close() removes it.
            await setup
            raise

    async def start(self, key, argv, cwd=None, *, terminal_fd=None):
        if terminal_fd is not None:
            if list(argv[:4]) != [sys.executable, "-I", "-c", _ATTACH]:
                raise WorkspaceToolError("Unexpected terminal setup.")
            self.terminal = True
            argv = argv[4:]
        if self.port and self.sandbox.system == "linux":
            self.preview = _Preview(self.port)
            address = self.sandbox.home / "preview.sock"
            await self.preview.open(address)
            argv = [sys._base_executable, "-IS", "-c", _FORWARD, str(address), str(self.port), *argv]
        return await super().start(key, argv, cwd, terminal_fd=terminal_fd)

    def _launch(self, argv, directory):
        cwd = self.sandbox.root / directory.relative_to(self.root)
        command, folder, options = self.sandbox.launch(argv, cwd, listen_port=self.port)
        if self.terminal:
            # Attach only the private slave PTY before the sandbox forbids TIOCSCTTY.
            # The fixed Python bootstrap execs the sandbox, never the requested command.
            command = [sys._base_executable, "-IS", "-c", _ATTACH, *command]
        return command, folder, options

    async def close(self):
        sandbox_status(self, "pending")
        if self.preview:
            await self.preview.close()
        await super().close()
        await asyncio.to_thread(self.resources.close)


class LocalServices:
    """Reuse the normal service checks and log handling, never publish server writes."""

    def __init__(self, root: Path, *, dependencies=None):
        self.root = root
        self.dependencies = dependencies
        self._active: dict[str, RuntimeTools] = {}
        self._kept: set[str] = set()
        self._pending: RuntimeTools | None = None

    async def _discard_pending(self):
        if self._pending:
            await self._pending.close()
            self._pending = None

    async def prepare(self, name: str, arguments: dict) -> PreparedTool:
        # The worker serializes approvals. A previous unlaunched service was denied or interrupted.
        await self._discard_pending()
        if name == "service":
            args = Service.model_validate(arguments)
            key = args.name
            port = args.ready_port
        elif name == "terminal":
            args = TerminalRequest.model_validate(arguments)
            key = "terminal:" + args.name
            port = None
        else:
            raise WorkspaceToolError("Expected a service or terminal.")
        start = args.action == "start"
        if start:
            if key in self._active:
                raise WorkspaceToolError(f"Stop the current {name} before reusing its name.")
            if len(self._active) >= 32:
                raise WorkspaceToolError("Stop an existing process before starting another.")
            runtime = RuntimeTools(_ServiceProcesses(self.root, port, dependencies=self.dependencies))
        elif key in self._active:
            runtime = self._active[key]
        else:
            raise WorkspaceToolError(f"Unknown {name}.")
        tool = runtime.prepare(name, arguments)
        if start:
            self._pending = runtime
            try:
                with checking_sandbox(runtime.processes):
                    await runtime.processes.isolate()
            except BaseException:
                await self._discard_pending()
                raise

        async def execute():
            processes = runtime.services if name == "service" else runtime.terminals
            if not start:
                if self._active.get(key) is not runtime:
                    raise WorkspaceToolError(f"Unknown {name}.")
                try:
                    return await tool.execute()
                finally:
                    if args.name not in processes:
                        await self._remove(key)
            if self._pending is not runtime:
                raise WorkspaceToolError(f"This {name} approval is no longer pending.")
            self._pending = None
            try:
                result = await tool.execute()
                instance = processes.get(args.name)
                if instance and instance.process.returncode is None:
                    self._active[key] = runtime
                return result
            finally:
                if self._active.get(key) is not runtime:
                    await runtime.close()

        if name == "service" and start:
            preview = f"Sandboxed service · /keep {key} to keep it running after this task\n{args.model_dump_json(indent=2)}"
            return PreparedTool(preview, execute, auto_eligible=True)
        preview = tool.approval.replace("Host terminal", "Sandboxed terminal", 1) if tool.approval else None
        return PreparedTool(preview, execute)

    def keep(self, name: str) -> bool:
        runtime = self._active.get(name)
        service = runtime.services.get(name) if runtime else None
        if not service or service.process.returncode is not None:
            return False
        self._kept.add(name)
        return True

    async def _remove(self, key):
        self._kept.discard(key)
        await self._active.pop(key).close()

    async def end_task(self):
        await self._discard_pending()
        await asyncio.gather(*(self._remove(key) for key in self._active.keys() - self._kept))

    async def close(self):
        self._kept.clear()
        await self.end_task()
