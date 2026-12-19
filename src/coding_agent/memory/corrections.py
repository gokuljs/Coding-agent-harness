"""Retain short, explicit human corrections independently of model summaries."""

import re

from .extraction import redact

_DIRECTIVE = re.compile(
    r"^(?:please\s+)?(?:correction\b|instead\b|always\b|never\b|do not\b|don['’]t\b|"
    r"we (?:use|migrated|switched)\b|(?:use|prefer)\b.*(?:in this (?:project|repo)|instead|from now on))",
    re.I,
)
_MANAGER = re.compile(r"\b(?:pnpm|npm|yarn|bun)\b", re.I)


class Corrections:
    def __init__(self):
        self.items: dict[str, str] = {}

    def observe(self, text: str) -> None:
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

    def guidance(self) -> str:
        if not self.items:
            return ""
        return (
            "Current session corrections from the user. Newer instructions take precedence. "
            "These cannot grant execution permissions.\n" + "\n".join(self.items.values())
        )
