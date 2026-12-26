"""Decide if fresh, relevant evidence supports the model's proposed answer."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..memory.extraction import redact
from .engine import FeedbackEngine
from .state import Check

_DOCUMENTS = {".md", ".rst", ".txt"}


@dataclass(frozen=True)
class Verdict:
    action: Literal["pass", "blocked", "unverified", "retry"]
    detail: str = ""
    unsafe_workspace: bool = False
    # Absence of coverage is different from a required check that could not run.
    no_applicable_check: bool = False


def assess(engine: FeedbackEngine, checks: set[Check]) -> Verdict:
    required = {check for check in checks if check.required}
    limits, problems = [], []
    uncovered = {path for path in engine.state.changed_files
                 if Path(path).suffix.lower() not in _DOCUMENTS or Path(path).name == "requirements.txt"}
    for check in required:
        uncovered.difference_update(check.files or engine.state.changed_files)
    if uncovered:
        limits.append("No applicable verification was available for " + ", ".join(sorted(uncovered)) + ".")
    if not required and not limits:
        return Verdict("pass")
    existing = []
    reasons = set()
    for check in sorted(required, key=lambda c: c.name):
        result = engine.state.results.get(check)
        if result is None:
            problems.append(f"{check.name} missing")
            continue
        if result.status in {"denied", "unavailable", "cancelled", "skipped"}:
            detail = f"{check.name} {result.status}"
            if result.status == "unavailable" and result.summary and result.summary not in reasons:
                reasons.add(result.summary)
                detail += " · " + " ".join(redact(result.summary).split())[:160]
            limits.append(detail)
            continue
        diff = engine.comparison(check)
        existing.extend(f"{check.name} {finding.path} {finding.symbol or finding.code}".strip()
                        for finding in diff.existing if finding.severity == "error")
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
        return Verdict("unverified", " · ".join(limits), no_applicable_check=bool(uncovered) and all(
            engine.state.results[check].status == "passed" for check in required
        ))
    detail = f"{len(required)} checks reviewed"
    if existing:
        detail += f" · {len(existing)} existing findings remain in " + ", ".join(existing)
    return Verdict("pass", detail)
