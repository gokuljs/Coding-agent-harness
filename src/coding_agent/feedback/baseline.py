"""Compare findings by identity and multiplicity, independent of line movement."""

from collections import defaultdict, deque
from dataclasses import dataclass

from .state import CheckResult, Finding


@dataclass(frozen=True)
class Comparison:
    new: tuple[Finding, ...] = ()
    existing: tuple[Finding, ...] = ()
    resolved: tuple[Finding, ...] = ()
    unknown: tuple[Finding, ...] = ()


def _identity(finding: Finding) -> tuple[str, ...]:
    return (
        finding.path, finding.symbol, finding.code, finding.severity,
        finding.message, finding.context.strip(),
    )


def compare(before: CheckResult | None, after: CheckResult) -> Comparison:
    if (not before or before.status not in ("passed", "failed")
            or after.status not in ("passed", "failed")
            or (before.status == "failed" and not before.findings)):
        return Comparison(unknown=after.findings)
    remaining = defaultdict(deque)
    for finding in before.findings:
        remaining[_identity(finding)].append(finding)
    new, existing = [], []
    for finding in after.findings:
        candidates = remaining[_identity(finding)]
        if candidates:
            candidates.popleft()
            existing.append(finding)
        else:
            new.append(finding)
    resolved = tuple(item for group in remaining.values() for item in group)
    return Comparison(tuple(new), tuple(existing), resolved)
