"""Mediate Local changes between task-owned processes and the real checkout."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from .native_sandbox import NativeSandbox
from .task_workspace import TaskWorkspace
from .tools import CommandResult, PreparedTool, WorkspaceToolError, WorkspaceTools, _run


class LocalActions:
    def __init__(self, tools: WorkspaceTools, review: Callable[[str], Awaitable[bool]]):
        self.tools = tools
        self.review = review
        self.work: TaskWorkspace | None = None
        self.sandbox: NativeSandbox | None = None
        self.copy: WorkspaceTools | None = None

    async def _start(self) -> None:
        if self.work is None:
            self.work = await asyncio.to_thread(TaskWorkspace, self.tools.root)
            self.copy = WorkspaceTools(self.work.path)
        if self.sandbox is None:
            sandbox = NativeSandbox(self.work.path)
            try:
                await asyncio.to_thread(sandbox.verify)
            except BaseException:
                sandbox.close()
                raise
            self.sandbox = sandbox

    async def prepare(self, name: str, arguments: dict) -> PreparedTool:
        if name == "command_output" and self.copy:
            return await self.copy.prepare(name, arguments)
        if name not in {"write", "edit", "bash"}:
            return await self.tools.prepare(name, arguments)
        try:
            await self._start()
        except OSError as exc:
            if name == "bash":
                raise WorkspaceToolError("Cannot verify the native sandbox. Command blocked.") from exc
            # Preserve normal diff review without advertising automatic execution.
            return await self.tools.prepare(name, arguments)
        work, sandbox, tools = self.work, self.sandbox, self.copy
        assert work and sandbox and tools
        if name != "bash":
            await asyncio.to_thread(work.prepare, dependencies=False)
            # This writes only the isolated copy. Freeze the exact diff before asking.
            staged = await tools.prepare(name, arguments)
            result = await staged.execute()
            patch = await asyncio.to_thread(work.changes)
            if patch.empty and staged.approval:
                raise WorkspaceToolError("This target cannot be published from the working copy.")

            async def publish():
                patch.apply()
                return result

            return PreparedTool(patch.preview, publish, auto_eligible=not patch.needs_approval)

        async def run(argv: list[str], cwd: Path, timeout: int, *, stop_on_limit=False):
            command, directory, options = sandbox.launch(argv, cwd)
            return await _run(command, directory, timeout, stop_on_limit=stop_on_limit, sandbox_env=options["env"])

        # Validate the user's working directory before the approval, then revalidate
        # the corresponding directory inside the private copy at launch.
        original = await self.tools.prepare(name, arguments)
        preview = (original.approval or "").replace("Host Bash", "Sandboxed Bash", 1)

        async def execute():
            await asyncio.to_thread(work.prepare)
            tools._run_process = run
            result = await (await tools.prepare(name, arguments)).execute()
            if isinstance(result, CommandResult) and not result.timed_out and result.exit_code == 0:
                patch = await asyncio.to_thread(work.changes)
                if not patch.empty:
                    if patch.needs_approval and not await self.review(patch.preview):
                        raise WorkspaceToolError("The user declined the changes. No files were applied.")
                    patch.apply()
            return result

        return PreparedTool(preview, execute, auto_eligible=True)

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
