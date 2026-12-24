"""Mediate Local changes between task-owned processes and the real checkout."""

from __future__ import annotations

import asyncio
import os
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import ValidationError

from .microvm_workspace import exportable
from .native_sandbox import IsolationError, NativeSandbox
from .sandbox_status import checking_sandbox, sandbox_status
from .task_workspace import TaskDependencies, TaskWorkspace
from .tools import (
    MAX_PREVIEW_BYTES, CommandResult, PreparedTool, ToolArgumentError, WorkspaceToolError, WorkspaceTools,
    _Edit, _LocalBash, _Read, _Search, _Write, _run,
)

_FILE_ACTIONS = {"read": _Read, "write": _Write, "edit": _Edit}


class ActionBlocked(RuntimeError):
    """A request cannot proceed inside the selected isolation boundary."""


def _bash_request(arguments: dict) -> _LocalBash:
    try:
        return _LocalBash.model_validate(arguments)
    except ValidationError as error:
        # Unknown field names and values can contain arbitrary text. Use only fixed hints.
        hints = {
            ("command",): "command is required and must be a string of 1 to 8192 characters.",
            ("cwd",): "Use a nonempty workspace-relative path for cwd or omit it.",
            ("timeout_seconds",): "Use an integer from 1 to 120 for timeout_seconds.",
            ("network",): "Use a boolean (true or false) for network or omit it.",
        }
        unsupported = "Remove unsupported fields. Only command, cwd, timeout_seconds and network are allowed."
        messages = dict.fromkeys(hints.get(item["loc"], unsupported) for item in error.errors(include_input=False))
        raise ToolArgumentError("Invalid Local Bash arguments. " + " ".join(messages)) from None


def _ripgrep(root: Path) -> Path:
    # PATH can include the project (including its package manager's bin
    # directory). Search must never execute code supplied by the checkout.
    for location in ("/usr/bin", "/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin",
                     "~/.cargo/bin", "~/.local/bin"):
        candidate = Path(location).expanduser() / "rg"
        executable = candidate.resolve()
        if executable.is_relative_to(root) or candidate.is_relative_to(root):
            continue
        if executable.is_file() and os.access(executable, os.X_OK):
            return executable
    raise WorkspaceToolError("Install ripgrep outside the workspace in a standard binary directory.")


def _checked_path(value: str) -> Path:
    path = Path(value)
    if not value.isprintable() or "\\" in value or ".." in path.parts or path.anchor == "//":
        raise WorkspaceToolError("Use a file path without parent segments or control characters.")
    if not exportable(path.parts):
        raise WorkspaceToolError("This path is protected.")
    return path


def _external_version(files: WorkspaceTools, path: Path):
    # Check metadata only until the user approves. Pin the parent even for a
    # new file, and traverse every component without following any links.
    with files._directory(path.parent) as parent:
        directory = os.fstat(parent)
        try:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            version = None
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise WorkspaceToolError("Choose a regular file without symbolic or hard links.")
            version = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        return directory.st_dev, directory.st_ino, version


def _external_file(files: WorkspaceTools, name: str, request: _Read | _Write | _Edit) -> PreparedTool:
    path = Path(request.path).relative_to("/")
    if path == Path(".") or path.parts[0] in {"proc", "sys", "dev"} or any(p.startswith(".") for p in path.parts):
        raise WorkspaceToolError("Cannot request access to system files or private configuration.")
    try:
        version = _external_version(files, path)
    except OSError as exc:
        raise WorkspaceToolError("Choose an existing parent directory without symlinks.") from exc
    action = {"write": "Create or overwrite", "edit": "Edit", "read": "Read"}[name]
    preview = f"{action} one file outside the workspace?\n{request.model_dump_json(indent=2)}"
    if len(preview.encode()) > MAX_PREVIEW_BYTES:
        raise WorkspaceToolError("The approval preview exceeds 64 KiB. Propose a smaller change.")

    async def execute():
        if version != _external_version(files, path):
            raise WorkspaceToolError("The external file changed while awaiting approval.")
        prepared = await files.prepare(name, {**request.model_dump(), "path": str(path)})
        return await prepared.execute()

    return PreparedTool(preview, _one_use(execute))


async def _blocking(function, *args, **kwargs):
    # A cancelled asyncio thread keeps running. Finish the copy or probe
    # before end_task closes its directories and discards the task state.
    setup = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(setup)
    except asyncio.CancelledError:
        await setup
        raise


def _one_use(action: Callable[[], Awaitable[str]]) -> Callable[[], Awaitable[str]]:
    used = False

    async def execute():
        nonlocal used
        if used:
            raise WorkspaceToolError("This approval has already been used.")
        used = True
        return await action()

    return execute


class LocalActions:
    def __init__(self, tools: WorkspaceTools, review: Callable[[str], Awaitable[bool]], *, private=False):
        self.private = private
        self.tools = tools
        self.files = WorkspaceTools(tools.root, runtime=tools.runtime, single_link=True)
        self.dependencies = TaskDependencies(tools.root)
        self.review = review
        self.work: TaskWorkspace | None = None
        self.sandbox: NativeSandbox | None = None
        self.copy: WorkspaceTools | None = None

    def _start(self) -> None:
        if self.work is None:
            self.work = TaskWorkspace(self.tools.root, dependencies=self.dependencies)
            self.copy = WorkspaceTools(self.work.path)
        if self.sandbox is None:
            sandbox = NativeSandbox(self.work.path)
            try:
                sandbox.verify()
            except BaseException:
                sandbox.close()
                raise
            self.sandbox = sandbox

    async def prepare(
        self, name: str, arguments: dict, *, guard: Callable[[], None] | None = None,
        unattended: bool = False,
    ) -> PreparedTool:
        if name == "command_output" and self.copy:
            return await self.copy.prepare(name, arguments)
        if name in _FILE_ACTIONS:
            try:
                request = _FILE_ACTIONS[name].model_validate(arguments)
            except ValidationError as error:
                raise WorkspaceToolError(f"Invalid {name} arguments.") from error
            path = _checked_path(request.path)
            if path.is_absolute():
                if not path.is_relative_to(self.tools.root):
                    if unattended:
                        raise ActionBlocked("Access outside the selected workspace is blocked.")
                    external = WorkspaceTools(Path("/"), runtime=self.tools.runtime, single_link=True)
                    return _external_file(external, name, request)
                arguments = {**arguments, "path": str(path.relative_to(self.tools.root))}
            if name == "read":
                return await self.files.prepare(name, arguments)
        if name not in {"write", "edit", "bash", "grep", "glob"}:
            return await self.tools.prepare(name, arguments)
        request = _bash_request(arguments) if name == "bash" else None
        try:
            if self.sandbox is None:
                with checking_sandbox(self):
                    await _blocking(self._start)
        except OSError as exc:
            reason = str(exc) if isinstance(exc, IsolationError) else "Could not verify native isolation."
            if unattended:
                raise ActionBlocked("Could not verify native isolation.") from exc
            if name in {"bash", "grep", "glob"}:
                raise WorkspaceToolError(f"Command blocked. {reason}") from exc
            # Preserve normal diff review without advertising automatic execution.
            action = await self.files.prepare(name, arguments)
            preview = f"Approve all unavailable. {reason}\n\n{action.approval}"
            return PreparedTool(preview, _one_use(action.execute))
        work, sandbox, tools = self.work, self.sandbox, self.copy
        assert work and sandbox and tools
        if name in {"grep", "glob"}:
            try:
                search = _Search.model_validate(arguments)
            except ValidationError as error:
                raise WorkspaceToolError(f"Invalid {name} arguments.") from error
            _checked_path(search.path)
            executable = _ripgrep(self.tools.root)

            async def run_search(argv: list[str], cwd: Path, timeout: int, *, stop_on_limit=False):
                command, directory, options = sandbox.launch(
                    [str(executable), *argv[1:]], cwd, read_paths=(executable,),
                )
                return await _run(command, directory, timeout, stop_on_limit=stop_on_limit, sandbox_env=options["env"])

            prepared = tools._prepare_search(search, files_only=name == "glob", runner=run_search)
            await _blocking(work.prepare, dependencies=False)
            return prepared
        if request is None:
            await _blocking(work.prepare, dependencies=False)
            # This writes only the isolated copy. Freeze the exact diff before asking.
            staged = await tools.prepare(name, arguments)
            result = await staged.execute()
            patch = await _blocking(work.changes)
            if patch.empty and staged.approval:
                raise WorkspaceToolError("This target cannot be published from the working copy.")

            async def publish():
                if guard:
                    guard()
                patch.apply()
                return result

            return PreparedTool(patch.preview, publish, auto_eligible=self.private or not patch.needs_approval)

        async def run(argv: list[str], cwd: Path, timeout: int, *, stop_on_limit=False):
            command, directory, options = sandbox.launch(argv, cwd, network=request.network)
            return await _run(command, directory, timeout, stop_on_limit=stop_on_limit, sandbox_env=options["env"])

        # Validate the user's working directory before the approval, then revalidate
        # the corresponding directory inside the private copy at launch.
        original = self.tools._prepare_bash(request, runner=run)
        preview = (original.approval or "").replace("Host Bash", "Sandboxed Bash", 1)
        if request.network:
            preview = "Allow network access for this command and its children only?\n" + preview

        async def execute():
            await _blocking(work.prepare)
            if guard:
                guard()
            result = await tools._prepare_bash(request, runner=run).execute()
            if isinstance(result, CommandResult) and not result.timed_out and result.exit_code == 0:
                patch = await _blocking(work.changes, retain_dependencies=True)
                if not self.private and patch.needs_approval and not await self.review(patch.preview):
                    raise WorkspaceToolError("The user declined the changes. No files were applied.")
                if guard:
                    guard()
                patch.apply()
            return result

        return PreparedTool(preview, _one_use(execute), auto_eligible=not request.network)

    async def end_task(self):
        sandbox_status(self, "pending")
        if self.copy:
            await self.copy.runtime.close()
            self.copy = None
        if self.sandbox:
            self.sandbox.close()
            self.sandbox = None
        if self.work:
            self.work.close()
            self.work = None
        self.dependencies.close()
