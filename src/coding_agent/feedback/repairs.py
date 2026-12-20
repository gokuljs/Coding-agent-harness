"""Share repair attempts across handoffs without charging for repeated checks."""

from __future__ import annotations

from dataclasses import dataclass

from .state import Finding


class RepairLimit(RuntimeError):
    pass


@dataclass(eq=False)
class _Problem:
    attempts: int = 0


class RepairLedger:
    def __init__(self):
        self.known: dict[tuple, set[_Problem]] = {}

    def scope(self):
        return RepairScope(self)


class RepairScope:
    """A new scope per assignment, sharing the prompt's problem identities."""

    def __init__(self, ledger):
        self.ledger = ledger
        self.failed: dict[str, set[_Problem]] = {}
        self.reserved: set[_Problem] = set()
        self.previous: set[_Problem] = set()
        self.inherited: set[_Problem] = set()

    def child(self):
        scope = self.ledger.scope()
        scope.inherited = self.pending()
        return scope

    def pending(self):
        return self.inherited.union(*self.failed.values())

    @property
    def attempts(self):
        active = self.pending() or self.reserved or self.previous
        return max((problem.attempts for problem in active), default=0)

    def reserve(self, limit: int) -> bool:
        # No awaits between checking and debiting. Two parallel workers cannot
        # both spend the last attempt, even if they have different task IDs.
        if self.reserved:
            return False
        problems = self.pending()
        if any(problem.attempts >= limit for problem in problems):
            raise RepairLimit(f"Stopped after {limit} repair attempts.")
        for problem in problems:
            problem.attempts += 1
        self.reserved = problems
        return bool(problems)

    def observe(self, check: str, failures: list[Finding] | None):
        self.failed.pop(check, None)
        if failures is None:
            return
        # A changed message or line number alone is not a new problem.
        keys = {(check, f.path, f.symbol, f.code) for f in failures} or {(check,)}
        problems = set()
        for key in keys:
            known = self.ledger.known.get(key)
            if not known:
                known = self.reserved or self.previous or {_Problem()}
                self.ledger.known[key] = set(known)
            problems.update(known)
        self.failed[check] = problems

    def end_batch(self, *, changed: bool):
        if not self.reserved:
            return
        if changed:
            self.previous = self.reserved
            self.inherited.clear()
        else:
            for problem in self.reserved:
                problem.attempts -= 1
        self.reserved = set()
