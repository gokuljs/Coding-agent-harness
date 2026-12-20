"""Mediate Local changes between task-owned processes and the real checkout."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from pydantic import ValidationError

from .native_sandbox import NativeSandbox
from .task_workspace import TaskWorkspace
from .tools import CommandResult, PreparedTool, WorkspaceToolError, WorkspaceTools, _LocalBash, _run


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
    def __init__(self, tools: WorkspaceTools, review: Callable[[str], Awaitable[bool]]):
        self.tools = tools
        self.review = review
        self.work: TaskWorkspace | None = None
        self.sandbox: NativeSandbox | None = None
        self.copy: WorkspaceTools | None = None

    def _start(self) -> None:
        if self.work is None:
            self.work = TaskWorkspace(self.tools.root)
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
    ) -> PreparedTool:
        if name == "command_output" and self.copy:
            return await self.copy.prepare(name, arguments)
        if name not in {"write", "edit", "bash"}:
            return await self.tools.prepare(name, arguments)
        try:
            await _blocking(self._start)
        except OSError as exc:
            if name == "bash":
                raise WorkspaceToolError("Cannot verify the native sandbox. Command blocked.") from exc
            # Preserve normal diff review without advertising automatic execution.
            return await self.tools.prepare(name, arguments)
        work, sandbox, tools = self.work, self.sandbox, self.copy
        assert work and sandbox and tools
        if name != "bash":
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

            return PreparedTool(patch.preview, publish, auto_eligible=not patch.needs_approval)

        try:
            request = _LocalBash.model_validate(arguments)
        except ValidationError as error:
            raise WorkspaceToolError("Invalid Local Bash arguments. Use a boolean for network.") from error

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
                patch = await _blocking(work.changes)
                if not patch.empty:
                    if patch.needs_approval and not await self.review(patch.preview):
                        raise WorkspaceToolError("The user declined the changes. No files were applied.")
                    if guard:
                        guard()
                    patch.apply()
            return result

        return PreparedTool(preview, _one_use(execute), auto_eligible=not request.network)

    async def end_task(self):
        if self.copy:
            await self.copy.runtime.close()
            self.copy = None
        if self.sandbox:
            self.sandbox.close()
            self.sandbox = None
        if self.work:
            self.work.close()
            self.work = None
