"""Decide if fresh, relevant evidence supports the model's proposed answer."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .engine import FeedbackEngine
from .state import Check

_SOURCE = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go", ".rs"}
_BUILD = {"package.json", "pyproject.toml", "Cargo.toml", "go.mod", "tsconfig.json", "Makefile"}


@dataclass(frozen=True)
class Verdict:
    action: Literal["pass", "blocked", "unverified", "retry"]
    detail: str = ""


def assess(engine: FeedbackEngine, checks: set[Check]) -> Verdict:
    required = {check for check in checks if check.required}
    limits, problems = [], []
    uncovered = {path for path in engine.state.changed_files
                 if Path(path).suffix in _SOURCE or Path(path).name in _BUILD}
    for check in required:
        uncovered.difference_update(check.files or engine.state.changed_files)
    if uncovered:
        limits.append(f"No applicable verification was available for {len(uncovered)} changed files.")
    if not required and not limits:
        return Verdict("pass")
    existing = 0
    for check in sorted(required, key=lambda c: c.name):
        result = engine.state.results.get(check)
        if result is None:
            problems.append(f"{check.name} missing")
            continue
        if result.status in {"denied", "unavailable", "cancelled", "skipped"}:
            limits.append(f"{check.name} {result.status}")
            continue
        diff = engine.comparison(check)
        existing += len(diff.existing)
        if result.status == "passed":
            continue
        if (result.status == "failed" and diff.existing and not diff.new and not diff.unknown
                and any(f.severity == "error" for f in diff.existing)
                and all(f.path and f.path not in engine.state.changed_files for f in diff.existing
                        if f.severity == "error")):
            continue
        problems.append(f"{check.name} {result.status}")
    if problems:
        return Verdict("blocked", " · ".join(problems + limits))
    if limits:
        return Verdict("unverified", " · ".join(limits))
    detail = f"{len(required)} checks reviewed"
    if existing:
        detail += f" · {existing} existing findings remain"
    return Verdict("pass", detail)
