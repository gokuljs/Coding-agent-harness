"""Run one prompt's tree of specialist assignments, independent of model and storage."""

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from graphlib import CycleError, TopologicalSorter
from time import monotonic_ns
from types import MappingProxyType

from .roles import Role


class TransientError(Exception):
    """The runner confirmed the operation was temporary and is safe to repeat."""


@dataclass(frozen=True)
class Assignment:
    id: str
    role: str
    assignment: str
    depends_on: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()
    parent_id: str | None = None
    depth: int = 1


@dataclass(frozen=True)
class TaskResult:
    status: str = "completed"
    summary: str = ""
    files: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    patch: object | None = field(default=None, repr=False)
    revision: str = ""
    id: str = ""
    role: str = ""


@dataclass
class _Node:
    task: Assignment
    changed: asyncio.Event
    created: int = field(default_factory=monotonic_ns)
    job: asyncio.Task[None] | None = None
    result: TaskResult | None = None
    active: bool = False
    superseded: bool = False
    retries: int = 0


Runner = Callable[[Assignment, tuple[TaskResult, ...]], Awaitable[TaskResult]]


class Scheduler:
    def __init__(self, roles: Mapping[str, Role], runner: Runner, emit: Callable[[dict], None] | None = None,
                 *, max_active: int = 8):
        if type(max_active) is not int or not 1 <= max_active <= 8:
            raise ValueError("Expected one to eight active specialists.")
        self.roles = MappingProxyType(dict(roles))
        self._runner = runner
        self._emit = emit
        self._slots = asyncio.Semaphore(max_active)
        self._open: dict[str, _Node] = {}
        self._parents: dict[str, str | None] = {}
        self._cancelled = False

    def _report(self, node: _Node, status: str, detail: str = "", reason: str = "") -> None:
        if self._emit:
            task, result = node.task, node.result
            self._emit({
                "type": "agent", "id": task.id, "role": task.role, "parent_id": task.parent_id or "",
                "depth": task.depth, "assignment": task.assignment, "status": status, "detail": detail, "reason": reason,
                "retries": node.retries, "elapsed_ms": (monotonic_ns() - node.created) // 1_000_000,
                "files": list(result.files) if result else [], "checks": list(result.checks) if result else [],
            })

    def _validate(self, tasks: list[Assignment], parent: _Node | None, conflict: bool) -> tuple[str, ...]:
        if not tasks:
            raise ValueError("A batch needs at least one assignment.")
        if parent and parent.task.depth >= 3:
            raise ValueError("Maximum specialist depth is three.")
        allowed = self.roles[parent.task.role].children if parent else self.roles.keys()
        graph = {}
        for task in tasks:
            if not isinstance(task.id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", task.id):
                raise ValueError("Use a short task ID with letters, digits, hyphens or underscores.")
            if task.id in graph or task.id in self._parents or task.id in self._open:
                raise ValueError(f"Duplicate task ID {task.id}.")
            if not isinstance(task.role, str) or task.role not in self.roles or task.role not in allowed:
                raise ValueError(f"Unknown or forbidden role for {task.id}.")
            if task.role == "integration-agent" and (parent or not conflict):
                raise ValueError("The Integration Agent requires a conflict and supervisor review.")
            if not isinstance(task.assignment, str) or not task.assignment.strip():
                raise ValueError(f"Missing assignment for {task.id}.")
            for items in (task.depends_on, task.findings):
                if not isinstance(items, tuple) or not all(isinstance(item, str) for item in items):
                    raise ValueError("Dependencies and findings must be tuples of strings.")
            graph[task.id] = task.depends_on
        if any(key not in graph for links in graph.values() for key in links):
            raise ValueError("Every prerequisite must belong to this batch.")
        try:
            return tuple(TopologicalSorter(graph).static_order())
        except CycleError:
            raise ValueError("Task dependencies contain a cycle.") from None

    async def _acquire(self, node: _Node) -> None:
        await self._slots.acquire()
        node.active = True
        if self._cancelled or node.superseded:
            self._release(node)
            raise asyncio.CancelledError
        self._report(node, "running")

    def _release(self, node: _Node) -> None:
        if node.active:
            node.active = False
            self._slots.release()

    async def _run(self, node: _Node, inputs: tuple[TaskResult, ...]) -> None:
        while True:
            try:
                await self._acquire(node)
                result = await self._runner(node.task, inputs)
                if not isinstance(result, TaskResult):
                    raise TypeError("Expected a specialist result.")
            except TransientError:
                if node.retries < 2 and not self._cancelled and not node.superseded:
                    node.retries += 1
                    self._report(node, "queued", "Retrying a temporary error.", "retry")
                    self._release(node)
                    # Let ready siblings join the queue before this retry.
                    await asyncio.sleep(0)
                    continue
                result = TaskResult("failed", "Temporary error persisted after two retries.")
            except PermissionError:
                result = TaskResult("denied", "Permission denied.")
            except Exception as exc:
                # Error bodies may contain credentials or raw model inputs.
                result = TaskResult("failed", f"Specialist failed ({type(exc).__name__}).")
            finally:
                self._release(node)
            if not node.superseded and not self._cancelled:
                self._finish(node, result)
            return

    def _finish(self, node: _Node, result: TaskResult) -> None:
        node.result = replace(result, id=node.task.id, role=node.task.role,
                              patch=result.patch if result.status == "completed" else None)
        status = result.status if result.status in {"completed", "blocked", "cancelled"} else "failed"
        reason = {"blocked": "dependency_failed", "denied": "denied"}.get(result.status, "")
        self._report(node, status, "\n".join(filter(None, (result.summary, *result.issues))), reason)

    def _advance(self, node: _Node, batch: dict[str, _Node]) -> None:
        if node.result is not None:
            return
        if job := node.job:
            if not job.done():
                return
            node.job = None
            if not job.cancelled():
                job.result()
            if node.superseded:
                node.superseded = False
            else:
                self._finish(node, TaskResult("cancelled", "Assignment cancelled."))
                return
        if self._cancelled:
            self._finish(node, TaskResult("cancelled", "Prompt cancelled."))
            return
        dependencies = [batch[key].result for key in node.task.depends_on]
        blocked = [r.id for r in dependencies if r and r.status != "completed"]
        if blocked:
            self._finish(node, TaskResult("blocked", "Blocked by " + ", ".join(blocked)))
        elif all(dependencies):
            inputs = tuple(r for r in dependencies if r is not None)
            if dependencies:
                self._report(node, "queued", "Waiting for a slot.", "slots")
            node.job = asyncio.create_task(self._run(node, inputs))
            node.job.add_done_callback(lambda _: node.changed.set())

    @staticmethod
    def _stop(node: _Node) -> None:
        if node.job and not node.job.done() and not node.job.cancelling():
            node.job.cancel()
        node.changed.set()

    async def batch(self, assignments: Iterable[Assignment], *, parent_id: str | None = None,
                    conflict: bool = False) -> list[TaskResult]:
        """Wait for the entire sibling batch. Only the owner may consume these results."""
        if self._cancelled:
            raise asyncio.CancelledError
        parent = self._open.get(parent_id) if parent_id is not None else None
        if parent_id is not None and (not parent or not parent.active or parent.superseded):
            raise ValueError("Delegation requires an active parent.")
        tasks = list(assignments)
        order = self._validate(tasks, parent, conflict)
        depth = parent.task.depth + 1 if parent else 1
        changed = asyncio.Event()
        batch = {task.id: _Node(replace(task, parent_id=parent_id, depth=depth), changed) for task in tasks}
        if parent:
            self._release(parent)
            self._report(parent, "waiting", "Waiting for specialists.", "children")
        self._open.update(batch)
        try:
            for key, node in batch.items():
                self._parents[key] = parent_id
                if node.task.depends_on:
                    self._report(node, "queued", "Waiting for prerequisites.", "dependencies")
                else:
                    self._report(node, "queued", "Waiting for a slot.", "slots")
            while True:
                changed.clear()
                for key in order:
                    self._advance(batch[key], batch)
                if all(node.result for node in batch.values()):
                    break
                await changed.wait()
        except BaseException:
            for node in batch.values():
                self._stop(node)
            await asyncio.gather(*(n.job for n in batch.values() if n.job), return_exceptions=True)
            for node in batch.values():
                if node.result is None:
                    self._finish(node, TaskResult("cancelled", "Assignment cancelled."))
            raise
        finally:
            for key in batch:
                del self._open[key]
        if parent:
            self._report(parent, "queued", "Waiting to resume.", "resume")
            await self._acquire(parent)
        return [node.result for node in batch.values() if node.result is not None]

    def steer(self, task_id: str, correction: str) -> bool:
        """Discard superseded work, including results still held at a batch barrier."""
        if task_id not in self._open or self._cancelled or not correction.strip():
            return False
        affected = {task_id}
        while True:
            derived = {key for key, n in self._open.items() if affected.intersection(n.task.depends_on)}
            if derived <= affected:
                break
            affected.update(derived)
        # The parent's cancelled batch awaits its descendants before the replacement
        # runs. The new assignment may reuse the same nested task IDs.
        retired = set()
        for key, parent in self._parents.items():
            if parent in affected or parent in retired:
                retired.add(key)
        for key in retired:
            del self._parents[key]
        for key in affected:
            node = self._open[key]
            node.task = replace(node.task, assignment=f"{node.task.assignment}\n\nUser correction: {correction}")
            node.result = None
            node.superseded = node.job is not None
            self._stop(node)
            self._report(node, "queued", "Updated by user steering.", "steer")
        return True

    async def cancel(self) -> None:
        """Invalidate all work in this prompt, without touching the session's next prompt."""
        self._cancelled = True
        nodes = list(self._open.values())
        for node in nodes:
            if node.result and node.result.patch is not None:
                self._finish(node, TaskResult("cancelled", "Prompt cancelled."))
            self._stop(node)
        await asyncio.gather(*(n.job for n in nodes if n.job), return_exceptions=True)
