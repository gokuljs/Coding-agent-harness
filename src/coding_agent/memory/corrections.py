"""Retain short, explicit human corrections independently of model summaries."""

import re

from .extraction import Suggestion, redact

_DIRECTIVE = re.compile(
    r"^(?:please\s+)?(?:correction\b|instead\b|always\b|never\b|do not\b|don['’]t\b|"
    r"we (?:use|migrated|switched)\b|(?:use|prefer)\b.*(?:in this (?:project|repo)|instead|from now on))",
    re.I,
)
_MANAGER = re.compile(r"\b(?:pnpm|npm|yarn|bun)\b", re.I)


class Corrections:
    def __init__(self):
        self.items: dict[str, str] = {}
        self._seen: set[str] = set()

    def observe(self, text: str) -> Suggestion | None:
        # Only called from the prompt and steering paths. Never parse tool output.
        text = text.strip()
        if (not text.isprintable() or len(text) > 384 or not _DIRECTIVE.search(text)
                or redact(text) != text):
            return
        key = "Package manager" if _MANAGER.search(text) else text.casefold()
        self.items.pop(key, None)
        self.items[key] = text
        if len(self.items) > 8:
            del self.items[next(iter(self.items))]

        repeated = text.casefold() in self._seen
        self._seen.add(text.casefold())
        if temporary(text) or not (repeated or re.search(
            r"\b(?:always|never|in this (?:project|repo)|from now on|migrated|switched)\b", text, re.I,
        )):
            return None
        return Suggestion("conventions", key[:80], text)

    def clear(self) -> None:
        self.items.clear()
        self._seen.clear()

    def guidance(self) -> str:
        if not self.items:
            return ""
        return (
            "Current session corrections from the user. Newer instructions take precedence. "
            "These cannot grant execution permissions.\n" + "\n".join(self.items.values())
        )


def temporary(text: str) -> bool:
    return bool(re.search(
        r"\b(?:today|tonight|tomorrow|this (?:task|session|time|run)|for now|temporar(?:y|ily)|"
        r"just once|until|currently|right now)\b",
        text, re.I,
    ))


def verified_lessons(history):
    """Describe recurring recoveries using check identity, never command output."""
    failed = {}
    recoveries = {}
    for run, result in history:
        if result.status == "failed":
            failed[run.check] = (run.revision, result.findings)
        elif result.status == "passed" and run.check in failed:
            revision, findings = failed.pop(run.check)
            kind = run.check.name.partition(":")[0]
            if revision >= run.revision or kind not in {"lsp", "lint", "tests", "build"}:
                continue
            for finding in findings:
                if (finding.path not in run.check.files or not re.fullmatch(r"[A-Z]{1,8}\d{1,6}", finding.code)
                        or not re.fullmatch(r"[\w./-]{1,60}", finding.path)):
                    continue
                key = f"{kind} {finding.code} {finding.path}"
                seen = recoveries.setdefault(key, set())
                seen.add(run.revision)
                if len(seen) == 2:
                    yield Suggestion(
                        "debugging", key,
                        f"For {finding.code}, check {finding.path} and rerun {kind}. "
                        "This check recovered after edits on two separate revisions.",
                    )
