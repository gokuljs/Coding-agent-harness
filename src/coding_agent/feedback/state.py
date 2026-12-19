"""Revision-scoped evidence owned by the harness, outside the conversation."""

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal

Status = Literal[
    "pending", "running", "passed", "failed", "stale", "unavailable",
    "denied", "skipped", "unknown", "cancelled",
]


@dataclass(frozen=True)
class Finding:
    path: str
    message: str
    code: str = ""
    line: int = 0
    column: int = 0
    severity: str = "error"
    symbol: str = ""
    context: str = ""


@dataclass(frozen=True)
class Check:
    name: str
    definition: str
    files: frozenset[str]
    required: bool = True
    dependencies: frozenset[str] = frozenset()


@dataclass(frozen=True)
class CheckResult:
    status: Status
    findings: tuple[Finding, ...] = ()
    summary: str = ""
    duration_ms: int = 0


@dataclass(frozen=True)
class Run:
    workspace: str
    environment: str
    check: Check
    revision: int


class Evidence:
    def __init__(self, workspace: str, environment: str):
        self.workspace = workspace
        self.environment = environment
        self.revision = 0
        self.changed_files: set[str] = set()
        self.results: dict[Check, CheckResult] = {}
        self.runs: dict[Check, Run] = {}
        self.history: deque[tuple[Run, CheckResult]] = deque(maxlen=100)

    def change(self, files: Iterable[str]) -> None:
        changed = set(files)
        if not changed:
            return
        self.changed_files.update(changed)
        self.revision += 1
        for check, result in self.results.items():
            if not check.files or changed.intersection(check.files) or changed.intersection(check.dependencies):
                self.results[check] = replace(result, status="stale")

    def begin(self, check: Check) -> Run:
        for previous, result in self.results.items():
            if previous.name == check.name and previous.files == check.files and previous.definition != check.definition:
                self.results[previous] = replace(result, status="stale")
        run = Run(self.workspace, self.environment, check, self.revision)
        self.runs[check] = run
        self.results[check] = CheckResult("running")
        return run

    def finish(self, run: Run, result: CheckResult) -> bool:
        # A retry at the same revision also supersedes an outstanding run.
        if self.runs.get(run.check) is not run or self.results[run.check].status != "running":
            return False
        self.results[run.check] = result
        self.history.append((run, result))
        return True
