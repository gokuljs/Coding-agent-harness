"""Model-callable checks with session-owned services and bounded output."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import socket
from typing import Literal

from pydantic import Field

from ...tools import PreparedTool, WorkspaceToolError, _Arguments
from ..configuration import load_settings
from ..execution.processes import ProcessManager
from .browser import BrowserRequest, BrowserResult, inspect
from .destinations import Destinations
from .http import HttpRequest, verify
from .terminal import Terminal, TerminalRequest


class Service(_Arguments):
    action: Literal["start", "status", "stop"]
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    argv: list[str] = Field(default_factory=list, max_length=128)
    cwd: str = "."
    ready_text: str = Field(default="", max_length=256)
    ready_port: int | None = Field(default=None, gt=0, le=65535)
    timeout_seconds: float = Field(default=10, ge=.1, le=60)


def redact(text: str) -> str:
    text = re.sub(r"(?i)\bbearer\s+[^\s,\"]+", "Bearer [redacted]", text)
    return re.sub(
        r"""(?ix)(?<![\w-])(["']?(?:[\w-]*(?:token|password|secret|api[_-]?key)|authorization|cookie)["']?\s*[:=]\s*)
            (?:"(?:\\.|[^"])*"|'(?:\\.|[^'])*'|[^\s,;&]+)""",
        r"\1[redacted]", text,
    )


class _Service:
    def __init__(self, process, args):
        self.process = process
        self.logs = bytearray()
        self.marker = args.ready_text.encode()
        self.found = not self.marker
        self.ready = False
        self.tasks = [asyncio.create_task(self._read(pipe)) for pipe in (process.stdout, process.stderr)]

    async def _read(self, pipe):
        while data := await pipe.read(4096):
            self.logs.extend(data)
            self.found |= self.marker in self.logs
            del self.logs[:-8192]

    async def status(self):
        code = self.process.returncode
        if code is not None:
            await asyncio.wait(self.tasks, timeout=.2)
            state = "crashed" if code else "exited"
        else:
            state = "ready" if self.ready else "running"
        return dict(status=state, exit_code=code, logs=redact(self.logs.decode("utf8", "replace")))

    async def wait(self, port):
        while self.process.returncode is None:
            if self.found:
                if port:
                    try:
                        _, writer = await asyncio.open_connection("127.0.0.1", port)
                    except OSError:
                        await asyncio.sleep(.05)
                        continue
                    writer.close()
                    await writer.wait_closed()
                self.ready = bool(self.marker or port)
                break
            await asyncio.sleep(.02)
        return await self.status()


RUNTIME_TOOLS = {
    "terminal": (TerminalRequest, "Start or interact with an approved PTY. Send keys, resize and inspect "
                 "the rendered screen. Stop the session when done."),
    "browser": (BrowserRequest, "Use Chromium to inspect a page, fill forms, click and check visible text at a viewport. "
                "Every extra origin requires explicit approval."),
    "verify_http": (HttpRequest, "Check the HTTP status and response text at an approved origin."),
    "service": (Service, "Start an approved development service, inspect logs and exit status, or stop it. "
                 "Supply argv and a readiness marker or loopback port when starting."),
}


class RuntimeTools:
    def __init__(self, processes: ProcessManager, *, guest=False):
        self.processes = processes
        self.guest = guest
        self.services: dict[str, _Service] = {}
        self.terminals: dict[str, Terminal] = {}

    def prepare(self, name, arguments):
        schema, _ = RUNTIME_TOOLS[name]
        args = schema.model_validate(arguments)

        def check_enabled():
            if name in {"service", "terminal"} and args.action == "stop":
                return
            section = "runtime" if name in {"service", "verify_http"} else name
            try:
                enabled = load_settings(self.processes.root).active(section)
            except (OSError, ValueError) as error:
                raise WorkspaceToolError("Cannot read the settings in .cipher/feedback.toml.") from error
            if not enabled:
                raise WorkspaceToolError(f"{name} is disabled in .cipher/feedback.toml.")

        check_enabled()
        approval = None
        if name in ("verify_http", "browser"):
            try:
                policy = Destinations([args.url, *getattr(args, "extra_origins", [])], guest=self.guest)
            except ValueError as exc:
                raise WorkspaceToolError(str(exc)) from exc
            approval = self.preview(name, args)
        elif args.action == "start":
            if not args.argv:
                raise WorkspaceToolError("Provide the executable and its arguments.")
            if self.guest and name == "service" and args.ready_port == 8080:
                raise WorkspaceToolError("Port 8080 is reserved for the guest runner.")
            approval = self.preview(name, args)

        elif name == "terminal" and args.action == "interact":
            approval = self.preview(name, args)

        async def execute():
            try:
                # The project can change while the approval prompt is open.
                check_enabled()
                if name == "terminal":
                    result = await self.terminal(args)
                elif name == "browser":
                    result = await inspect(args, self.guest, self.processes, redact)
                    encoded = result.pop("png", None)
                    if encoded and args.share_screenshot:
                        return BrowserResult(json.dumps(result), base64.b64decode(encoded, validate=True))
                elif name == "verify_http":
                    result = await verify(args, policy, redact)
                else:
                    result = await self.service(args)
            except ValueError as exc:
                raise WorkspaceToolError(str(exc)) from exc
            return json.dumps(result, ensure_ascii=False)

        return PreparedTool(approval, execute)

    def preview(self, name, args):
        location = "Sandbox" if self.guest else "Host"
        share = " and send the screenshot to the configured vision model" if getattr(args, "share_screenshot", False) else ""
        return f"{location} {name}{share}\n{args.model_dump_json(indent=2)}"

    async def service(self, args: Service):
        key = args.name
        if args.action != "start":
            if key not in self.services:
                raise ValueError("Unknown service.")
            if args.action == "status":
                return await self.services[key].status()
            await self._stop(key)
            return {"status": "stopped"}
        if key in self.services:
            raise ValueError("Stop the current service before reusing its name.")
        if args.ready_port:
            # An existing listener would satisfy the readiness probe immediately.
            try:
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", args.ready_port))
            except OSError as exc:
                raise ValueError(f"Readiness port {args.ready_port} is unavailable.") from exc
        process = await self.processes.start(key, args.argv, self.processes.root / args.cwd)
        service = self.services[key] = _Service(process, args)
        try:
            async with asyncio.timeout(args.timeout_seconds):
                return await service.wait(args.ready_port)
        except TimeoutError:
            await self._stop(key)
            return {**await service.status(), "status": "timeout"}
        except BaseException:
            await self._stop(key)
            raise

    async def terminal(self, args):
        key = args.name
        if args.action == "start":
            if key in self.terminals or not args.argv:
                raise ValueError("Provide a command and an unused terminal name.")
            self.terminals[key] = Terminal(args, self.processes)
        elif key not in self.terminals:
            raise ValueError("Unknown terminal.")
        elif args.action == "stop":
            await self.terminals.pop(key).close()
            return {"status": "stopped"}
        terminal = self.terminals[key]
        try:
            if args.action == "start":
                await terminal.start(args)
            result = await terminal.frame(args)
            result["screen"] = redact(result["screen"])
            return result
        except BaseException:
            await self.terminals.pop(key).close()
            raise

    async def _stop(self, key):
        service = self.services.pop(key)
        await self.processes.stop(key)
        await asyncio.gather(*service.tasks, return_exceptions=True)

    async def close(self):
        for name in list(self.terminals):
            await self.terminals.pop(name).close()
        for name in list(self.services):
            await self._stop(name)
        await self.processes.close()
