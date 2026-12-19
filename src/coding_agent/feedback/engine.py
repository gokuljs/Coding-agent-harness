"""Schedule provider work for a single session and coalesce duplicate requests."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Protocol

from .changes import Snapshot, difference, snapshot
from .state import Check, CheckResult, Evidence, Run


class Provider(Protocol):
    def checks(self, event: str, files: frozenset[str]) -> Iterable[Check]: ...

    async def run(self, check: Check) -> CheckResult: ...


class FeedbackEngine:
    def __init__(self, root: Path, environment: str = "local", providers: Iterable[Provider] = ()):
        self.root = root.resolve()
        self.state = Evidence(str(self.root), environment)
        self.providers = list(providers)
        self.refresh: Callable[[], Awaitable[None]] | None = None
        self.batch: set[str] = set()
        self.notices: deque[str] = deque(maxlen=5)
        self._jobs: dict[Check, asyncio.Task] = {}
        # Approvals and the guest runner each handle one request at a time.
        self._slot = asyncio.Lock()

    def begin_turn(self) -> None:
        self.state.changed_files.clear()
        self.batch.clear()
        self.notices.clear()
        for provider in self.providers:
            if reset := getattr(provider, "begin_turn", None):
                reset()

    def on_tool(self, name: str, outcome: str, content: str) -> None:
        for provider in self.providers:
            if callback := getattr(provider, "on_tool", None):
                if notice := callback(name, outcome, content):
                    self.notices.append(notice[:512])

    async def before_tool(self, name: str, arguments: dict) -> Snapshot | None:
        if self.refresh:
            await self.refresh()
        if name not in {"write", "edit"} and self.state.environment == "local":
            return await asyncio.to_thread(snapshot, self.root)
        return None

    async def after_tool(self, name: str, arguments: dict, before: Snapshot | None, result: object) -> None:
        if self.refresh:
            await self.refresh()
        if name in {"write", "edit"}:
            changed = {str(Path(arguments["path"]))} if result is not None else set()
        elif before is not None:
            changed = difference(before, await asyncio.to_thread(snapshot, self.root))
        else:
            changed = {item["path"] for item in getattr(result, "changes", ())
                       if isinstance(item, dict) and isinstance(item.get("path"), str)}
        if changed:
            self.batch.update(changed)
            await self.dispatch("file_changed", changed)

    async def finish_batch(self) -> None:
        if self.batch:
            files, self.batch = self.batch, set()
            await self.dispatch("edit_batch_completed", files)

    async def dispatch(self, event: str, files: Iterable[str] | None = None) -> set[Check]:
        scope = frozenset(self.state.changed_files if files is None else files)
        if event == "file_changed":
            self.state.change(scope)
            for check, task in list(self._jobs.items()):
                if self.state.results[check].status == "stale":
                    task.cancel()
                    del self._jobs[check]
        selected = {}
        for provider in self.providers:
            for check in provider.checks(event, scope):
                selected.setdefault(check, provider)
        for check, provider in selected.items():
            result = self.state.results.get(check)
            if result is None or result.status in ("stale", "pending"):
                run = self.state.begin(check)
                self._jobs[check] = asyncio.create_task(self._run(provider, run))
        jobs = {check: self._jobs[check] for check in selected if check in self._jobs}
        try:
            # A concurrent edit can cancel a check without cancelling its caller.
            await asyncio.gather(*jobs.values(), return_exceptions=True)
        finally:
            for check, task in jobs.items():
                if self._jobs.get(check) is task:
                    del self._jobs[check]
        return set(selected)

    async def _run(self, provider: Provider, run: Run) -> None:
        try:
            async with self._slot:
                result = await provider.run(run.check)
        except asyncio.CancelledError:
            self.state.finish(run, CheckResult("cancelled"))
            raise
        except Exception as error:
            result = CheckResult("unavailable", summary=type(error).__name__)
        if self.state.finish(run, result):
            for observer in self.providers:
                if callback := getattr(observer, "on_result", None):
                    if notice := callback(run, result):
                        self.notices.append(notice[:512])

    async def close(self) -> None:
        jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
