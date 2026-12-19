"""Read project preferences. Execution grants never come from the checkout."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ..microvm_workspace import open_parent, read_entry

_COMMAND_CHECKS = {"lsp", "lint", "tests", "build"}
_OPTIONS = {
    "feedback": {"enabled", "max_repair_attempts", "discovery", "baseline"},
    "tests": {"strategy", "full_suite"},
    "lint": {"automatic"},
    "build": {"trigger"},
    "runtime": {"enabled"},
    "browser": {"enabled", "headless"},
    "terminal": {"enabled"},
    "memory": {"suggest_corrections", "require_approval"},
    "verification": {"enabled", "require_fresh_evidence"},
}
_CHOICES = {
    "strategy": ("targeted", "integration", "full"),
    "full_suite": ("when_required", "always", "never"),
    "trigger": ("structural_changes", "always"),
    "discovery": ("auto", "manual"),
    "baseline": ("lazy",),
}


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    max_repair_attempts: int = 3
    strategy: str = "targeted"
    full_suite: str = "when_required"
    options: dict = field(default_factory=dict)

    def active(self, name: str) -> bool:
        if name in _COMMAND_CHECKS and not self.active("verification"):
            return False
        return self.enabled and self.options.get(name, {}).get("enabled", True)

    def command(self, name: str) -> tuple[str, ...] | None:
        value = self.options.get(name, {}).get("command")
        return tuple(value) if value else None


def _valid(key: str, value: object) -> bool:
    if key == "command":
        return isinstance(value, list) and bool(value) and all(
            isinstance(arg, str) and arg.strip() and "\0" not in arg for arg in value
        )
    if key == "max_repair_attempts":
        return type(value) is int and 0 <= value <= 3
    if key in _CHOICES:
        return value in _CHOICES[key]
    if key in {"require_approval", "require_fresh_evidence", "headless"}:
        return value is True
    return isinstance(value, bool)


def load_settings(root: Path) -> Settings:
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with open_parent(directory, (".cipher", "feedback.toml")) as parent:
            entry = read_entry(parent, "feedback.toml", limit=64 * 1024)
    except FileNotFoundError:
        return Settings()
    finally:
        os.close(directory)
    if entry is None:
        return Settings()
    if entry.kind != "file":
        raise ValueError("Expected a regular .cipher/feedback.toml file.")
    data = tomllib.loads(entry.data.decode("utf-8"))
    for name, options in data.items():
        allowed = _OPTIONS.get(name, set()) | ({"enabled", "command"} if name in _COMMAND_CHECKS else set())
        if not allowed or not isinstance(options, dict):
            raise ValueError("Invalid section in .cipher/feedback.toml.")
        if any(key not in allowed or not _valid(key, value) for key, value in options.items()):
            raise ValueError(f"Invalid [{name}] setting in .cipher/feedback.toml.")
    general = data.get("feedback", {})
    tests = data.get("tests", {})
    return Settings(
        enabled=general.get("enabled", True),
        max_repair_attempts=general.get("max_repair_attempts", 3),
        strategy=tests.get("strategy", "targeted"),
        full_suite=tests.get("full_suite", "when_required"),
        options=data,
    )
