"""Schedule provider work for a single session and coalesce duplicate requests."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from pathlib import Path
from time import monotonic_ns
from typing import Protocol

from .baseline import Comparison, compare
from .changes import Snapshot, difference, snapshot
from .configuration import load_settings
from .discovery import discover
from .repairs import RepairScope
from .state import Check, CheckResult, Evidence, Run


class Provider(Protocol):
    def checks(self, event: str, files: frozenset[str]) -> Iterable[Check]: ...

    async def run(self, check: Check) -> CheckResult: ...


class FeedbackEngine:
    def __init__(self, root: Path, environment: str = "local", providers: Iterable[Provider] = ()):
        self.root = root.resolve()
        self.state = Evidence(str(self.root), environment)
        self.providers = list(providers)
        self.baselines: dict[Check, CheckResult] = {}
        self._declined: set[str] = set()
        self.refresh: Callable[[], Awaitable[Snapshot]] | None = None
        self._observed: Snapshot | None = None
        self.recording_path: str | None = None
        self.on_result: Callable[[Run, CheckResult], None] | None = None
        self.batch: set[str] = set()
        self.notices: deque[str] = deque(maxlen=5)
        self._jobs: dict[Check, asyncio.Task] = {}
        self._baseline_job: asyncio.Task | None = None
        self._cancelled = False
        # Approvals and the guest runner each handle one request at a time.
        self._slot = asyncio.Lock()
        self.repairs: RepairScope | None = None
        self.max_repair_attempts = 3
        self.repair_attempts = 0
        self._failed: dict[str, int] = {}
        self._last_cycle = -1
        self._batch_revision = 0
        self.last_request = -1

    def begin_turn(self) -> None:
        self.repair_attempts = 0
        self._failed.clear()
        self._last_cycle = self.last_request = -1
        self._batch_revision = 0
        self.state.changed_files.clear()
        self.state.results.clear()
        self.state.runs.clear()
        self.baselines.clear()
        self._declined.clear()
        self._cancelled = False
        self.batch.clear()
        self._observed = None
        self.notices.clear()
        for provider in self.providers:
            if reset := getattr(provider, "begin_turn", None):
                reset()

    def on_budget(self, remaining: int) -> None:
        for provider in self.providers:
            if callback := getattr(provider, "on_budget", None):
                if notice := callback(remaining):
                    self.notices.append(notice[:512])

    def on_tool(self, name: str, outcome: str, content: str) -> None:
        for provider in self.providers:
            if callback := getattr(provider, "on_tool", None):
                if notice := callback(name, outcome, content):
                    self.notices.append(notice[:512])

    def _target(self, arguments: dict) -> str:
        return str((self.root / arguments["path"]).relative_to(self.root))

    async def before_tool(self, name: str, arguments: dict) -> Snapshot | None:
        if self.refresh or self.state.environment == "local":
            await self._observe(self._observed)
        self.max_repair_attempts = load_settings(self.root).max_repair_attempts
        targets = frozenset([self._target(arguments)]) if name in {"write", "edit", "delete"} else frozenset()
        for provider in self.providers:
            for check in provider.checks("before_mutation", targets):
                if self._cancelled or check in self.baselines or check.name in self._declined:
                    continue
                if self.state.changed_files and (not check.files or check.files & self.state.changed_files):
                    # Never substitute a post-edit result for the original state.
                    continue
                baseline = await self._baseline(provider, check)
                self.baselines[check] = baseline
                if baseline.status in {"denied", "cancelled"}:
                    self._declined.add(check.name)
        return self._observed

    async def _observe(self, previous: Snapshot | None, known: Iterable[str] = ()) -> bool:
        # Keep the last successful observation if a post-execution read fails.
        current = await self.refresh() if self.refresh else await asyncio.to_thread(snapshot, self.root)
        self._observed = current
        changed = difference(previous, current) if previous is not None else set()
        if self.recording_path:
            changed.discard(self.recording_path)
        changed.update(known)
        await self._record_changes(changed)
        return bool(changed)

    async def refresh_changes(self) -> bool:
        # Text-only turns should never start or contact a guest.
        return self._observed is not None and await self._observe(self._observed)

    async def _baseline(self, provider: Provider, check: Check) -> CheckResult:
        async with self._slot:
            run = Run(self.state.workspace, self.state.environment,
                      replace(check, name=f"baseline:{check.name}"), self.state.revision)
            if self.on_result:
                self.on_result(run, CheckResult("running"))
            self._baseline_job = asyncio.create_task(provider.run(check))
            started = monotonic_ns()
            try:
                result = await self._baseline_job
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                result = CheckResult("cancelled")
            except Exception as error:
                result = CheckResult("unknown", summary=type(error).__name__)
            finally:
                self._baseline_job = None
            if self.on_result:
                self.on_result(run, replace(result, duration_ms=(monotonic_ns() - started) // 1_000_000))
            return result

    async def after_tool(self, name: str, arguments: dict, before: Snapshot | None, result: object) -> None:
        if name in {"write", "edit", "delete"}:
            changed = {self._target(arguments)} if result is not None else set()
        else:
            changed = {item["path"] for item in getattr(result, "changes", ())
                       if isinstance(item, dict) and isinstance(item.get("path"), str)}
        previous = before if before is not None else self._observed
        if previous is None:
            await self._record_changes(changed)
        else:
            await self._observe(previous, changed)

    async def _record_changes(self, changed: set[str]) -> None:
        if changed:
            if not self.batch:
                self._batch_revision = self.state.revision + 1
            self.batch.update(changed)
            await self.dispatch("file_changed", changed)

    def comparison(self, check: Check) -> Comparison:
        # A shell starts with unknown targets, and a batch can grow to include
        # multiple files. Reuse only the first run of the same package command.
        before = next((result for original, result in self.baselines.items()
                       if original.name == check.name and original.definition == check.definition), None)
        return compare(before, self.state.results[check])

    async def finish_batch(self) -> None:
        if self.batch:
            files, self.batch = self.batch, set()
            await self.dispatch("edit_batch_completed", files)

    async def verify(self, files: Iterable[str] | None = None) -> set[Check]:
        """An explicit request may retry a denied or unavailable check with new approval."""
        if self.refresh:
            await self.refresh()
        if not load_settings(self.root).active("verification"):
            raise ValueError("Verification is disabled in .cipher/feedback.toml.")
        scope = set(self.state.changed_files if files is None else files)
        if not scope:
            packages = await asyncio.to_thread(discover, self.root)
            scope = {str(path.relative_to(self.root)) for pkg in packages for path in pkg.manifests}
        self._declined.clear()
        self._cancelled = False
        return await self.dispatch("completion_requested", scope, force=True)

    async def dispatch(
        self, event: str, files: Iterable[str] | None = None, *, force: bool = False,
    ) -> set[Check]:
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
            if result is None or result.status in ("stale", "pending") or (force and check not in self._jobs):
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
        started = monotonic_ns()
        try:
            if self._cancelled:
                result = CheckResult("cancelled")
            elif run.check.name in self._declined:
                result = CheckResult("denied")
            else:
                async with self._slot:
                    if self.on_result:
                        self.on_result(run, CheckResult("running"))
                    started = monotonic_ns()
                    result = await provider.run(run.check)
                if result.status in {"denied", "cancelled"}:
                    self._declined.add(run.check.name)
        except asyncio.CancelledError:
            result = CheckResult("cancelled", duration_ms=(monotonic_ns() - started) // 1_000_000)
            if self.state.finish(run, result) and self.on_result:
                self.on_result(run, result)
            raise
        except Exception as error:
            result = CheckResult("unavailable", summary=type(error).__name__)
        if not result.duration_ms:
            result = replace(result, duration_ms=(monotonic_ns() - started) // 1_000_000)
        if self.state.finish(run, result):
            self._observe_cycle(run, result)
            if self.on_result:
                self.on_result(run, result)
            for observer in self.providers:
                if callback := getattr(observer, "on_result", None):
                    if notice := callback(run, result):
                        self.notices.append(notice[:512])

    def _observe_cycle(self, run: Run, result: CheckResult) -> None:
        if not run.check.required:
            return
        previous = self._failed.pop(run.check.name, None)
        if result.status not in ("passed", "failed", "unknown"):
            # An unavailable runner still blocks verification, but does not
            # give the agent a code failure to repair.
            if self.repairs:
                self.repairs.observe(run.check.name, None)
                self.repair_attempts = self.repairs.attempts
            return
        # Several edits and the following completion check may all recheck
        # one correction. Only a later batch can spend another attempt.
        cycle = self._batch_revision or run.revision
        if not self.repairs and previous is not None and previous < cycle and self._last_cycle != cycle:
            self.repair_attempts += 1
            self._last_cycle = cycle
        diff = self.comparison(run.check)
        failed = result.status != "passed" and (
            not diff.existing or diff.new or diff.unknown or
            any(not finding.path or finding.path in self.state.changed_files
                for finding in diff.existing if finding.severity == "error"))
        if failed:
            self._failed[run.check.name] = run.revision
        if self.repairs:
            errors = [finding for finding in result.findings if finding.severity == "error"]
            self.repairs.observe(run.check.name, errors if failed else None)
            self.repair_attempts = self.repairs.attempts

    @property
    def exhausted(self) -> bool:
        return bool(self._failed) and self.repair_attempts >= self.max_repair_attempts

    async def cancel(self) -> bool:
        runs = {job: self.state.runs[check] for check, job in self._jobs.items() if not job.done()}
        active = list(runs)
        if self._baseline_job is not None:
            active.append(self._baseline_job)
        if not active:
            return False
        # Stop the whole queue, including baselines and any automatic checks
        # scheduled by the approved edit. A new prompt or /verify can resume.
        self._cancelled = True
        for job in active:
            job.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        for job, run in runs.items():
            if job.cancelled():
                # A queued task might never have entered its coroutine.
                self.state.finish(run, CheckResult("cancelled"))
        return True

    async def close(self) -> None:
        await self.cancel()
