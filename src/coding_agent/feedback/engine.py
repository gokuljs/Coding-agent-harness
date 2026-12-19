"""Schedule provider work for a single session and coalesce duplicate requests."""

import asyncio
from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

from .state import Check, CheckResult, Evidence, Run


class Provider(Protocol):
    def checks(self, event: str, files: frozenset[str]) -> Iterable[Check]: ...

    async def run(self, check: Check) -> CheckResult: ...


class FeedbackEngine:
    def __init__(self, root: Path, environment: str = "local", providers: Iterable[Provider] = ()):
        self.root = root.resolve()
        self.state = Evidence(str(self.root), environment)
        self.providers = list(providers)
        self._jobs: dict[Check, asyncio.Task] = {}
        # Approvals and the guest runner each handle one request at a time.
        self._slot = asyncio.Lock()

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
        self.state.finish(run, result)

    async def close(self) -> None:
        jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
