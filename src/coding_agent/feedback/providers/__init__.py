"""Translate workspace events into approved, versioned verification checks."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ...microvm_workspace import exportable, open_parent, path_parts, read_entry
from ..configuration import Settings, load_settings
from ..discovery import Package, discover
from ..permissions import project_inputs, python_module
from ..state import Check, CheckResult, Finding, Run
from . import build, lint, testing
from .lsp import LanguageServerError, LanguageServers, SymbolQuery

Command = tuple[str, ...]
Authorize = Callable[[Command, Path, tuple[Path, ...]], Awaitable[str | None]]


class Output(Protocol):
    stdout: str
    stderr: str
    exit_code: int | None
    timed_out: bool
    truncated: bool


@dataclass(frozen=True)
class _Action:
    package: Package
    argv: Command
    document: str = ""
    fallback: Command = ()


_SERVERS = {
    "rust": ("rust-analyzer",),
    "go": ("gopls",),
    "python": ("pyright-langserver", "--stdio"),
    "typescript": ("typescript-language-server", "--stdio"),
    "javascript": ("typescript-language-server", "--stdio"),
}
_LANGUAGES = {
    ".rs": "rust",
    ".go": "go",
    ".py": "python", ".pyi": "python",
    ".ts": "typescript", ".tsx": "typescriptreact", ".mts": "typescript", ".cts": "typescript",
    ".js": "javascript", ".jsx": "javascriptreact", ".mjs": "javascript", ".cjs": "javascript",
}


def _family(language: str | None) -> str | None:
    if language and language.removesuffix("react") in {"typescript", "javascript"}:
        return "web"
    return language


def _source(root: Path, relative: str) -> str:
    parts = path_parts(relative)
    if not exportable(parts):
        raise ValueError("Document is outside the source workspace.")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with open_parent(directory, parts) as parent:
            entry = read_entry(parent, parts[-1], limit=2 * 1024 * 1024)
    finally:
        os.close(directory)
    if entry is None or entry.kind != "file":
        raise FileNotFoundError(relative)
    return entry.data.decode("utf-8")


def _diagnostic(path: str, item: dict) -> Finding:
    pos = item["range"]["start"]
    return Finding(
        path, item["message"], str(item.get("code", "")), pos["line"] + 1, pos["character"] + 1,
        {1: "error", 2: "warning", 3: "info", 4: "hint"}.get(item.get("severity"), "error"),
    )


def _fallback(package: Package, path: Path) -> Command:
    relative = str(path.relative_to(package.root))
    if relative.startswith("-"):
        relative = "./" + relative
    if package.language == "rust":
        return ("cargo", "check")
    if package.language == "go":
        return build.command(package)
    if _family(package.language) == "web":
        if "typecheck" in package.scripts:
            return (package.manager, "run", "typecheck")
        argv = ("tsc", "--noEmit", "--pretty", "false")
        if package.language == "javascript":
            argv += ("--allowJs", "--checkJs", relative)
        return argv
    return ("pyright", "--outputjson", relative)


def _affected(root: Path, packages: tuple[Package, ...], files: frozenset[str], package: Package):
    for relative in sorted(files):
        if not exportable(path_parts(relative)):
            continue
        path = root / relative
        if not path.is_relative_to(package.root):
            continue
        language = _LANGUAGES.get(path.suffix)
        if _family(language) != _family(package.language) and path not in package.manifests:
            continue
        if any(
            other.root != package.root and other.root.is_relative_to(package.root)
            and _family(other.language) == _family(package.language) and path.is_relative_to(other.root)
            for other in packages
        ):
            continue
        yield relative


def _enabled(settings: Settings, name: str) -> bool:
    manual = settings.options.get("feedback", {}).get("discovery") == "manual"
    return settings.active(name) and (not manual or settings.command(name) is not None)


class ProviderSet:
    """One engine provider per session. The root may be a local mirror of guest files."""

    def __init__(
        self, root: Path, processes, authorize: Authorize, execute: Callable[[Command, Path], Awaitable[Output]],
        *, effective_root: Path | None = None,
    ):
        self.root = root.resolve()
        self.effective_root = effective_root or processes.root
        self.authorize = authorize
        self.execute = execute
        self.servers = LanguageServers(processes)
        self._actions: dict[Check, _Action] = {}
        self._digests: dict[Path, str] = {}
        self._builds = build.Changes()
        self._revision = -1
        self._test_status: dict[Check, str] = {}

    def begin_turn(self) -> None:
        self._builds = build.Changes()
        self._actions.clear()
        self._test_status.clear()

    def on_result(self, run: Run, result: CheckResult) -> str | None:
        if not run.check.name.startswith("tests:") or result.status not in {"passed", "failed"}:
            return None
        if run.revision != self._revision:
            self._test_status.clear()
            self._revision = run.revision
        previous = self._test_status.get(run.check)
        self._test_status[run.check] = result.status
        if previous and previous != result.status:
            return f"Possibly flaky {run.check.name} at revision {run.revision}. Results changed from {previous} to {result.status}."
        return None

    def _dependencies(self, action: _Action) -> dict[str, str]:
        package = action.package
        inputs = project_inputs(self.root, package.root, action.argv, package.manifests)
        if action.fallback:
            inputs.update(project_inputs(self.root, package.root, action.fallback, ()))
        if action.document:
            # The source is an argument to the fallback, not part of its definition.
            inputs.discard(self.root / action.document)
        for argv in (action.argv, action.fallback):
            if argv and "/" in argv[0]:
                executable = (package.root / argv[0]).resolve()
                if executable.is_relative_to(self.root):
                    inputs.add(executable)
        dependencies = {}
        for path in sorted(inputs):
            if path not in self._digests:
                if path.is_file():
                    with path.open("rb") as stream:
                        self._digests[path] = hashlib.file_digest(stream, "sha256").hexdigest()
                else:
                    self._digests[path] = "missing"
            dependencies[str(path.relative_to(self.root))] = self._digests[path]
        return dependencies

    def _register(self, name: str, action: _Action, files: frozenset[str], *, required: bool = True) -> Check:
        try:
            dependencies = self._dependencies(action)
        except (OSError, ValueError, RecursionError):
            # Broken inputs must not prevent an edit that can fix them.
            return Check(name, "unreadable", files, required)
        package = str(action.package.root.relative_to(self.root))
        definition = json.dumps([action.argv, action.fallback, package, dependencies])
        check = Check(name, hashlib.sha256(definition.encode()).hexdigest(), files, required, frozenset(dependencies))
        self._actions[check] = action
        return check

    def _documents(self, package: Package, settings: Settings, affected: frozenset[str]) -> Iterable[Check]:
        if not _enabled(settings, "lsp"):
            return
        argv = settings.command("lsp") or _SERVERS.get(package.language)
        if not argv:
            return
        for relative in sorted(affected):
            path = self.root / relative
            if path.suffix not in _LANGUAGES or not path.is_file():
                continue
            action = _Action(package, argv, relative, _fallback(package, path))
            yield self._register(f"lsp:{relative}", action, frozenset([relative]))

    def checks(self, event: str, files: frozenset[str]) -> Iterable[Check]:
        # Share file hashes across checks in this discovery pass only.
        self._digests.clear()
        settings = load_settings(self.root)
        if not settings.enabled:
            return
        packages = discover(self.root)
        for package in packages:
            affected = frozenset(_affected(self.root, packages, files, package))
            if not affected and (files or event != "before_mutation"):
                continue
            if event in {"before_mutation", "file_changed", "completion_requested"}:
                yield from self._documents(package, settings, affected)
            if event not in {"before_mutation", "edit_batch_completed", "completion_requested"}:
                continue
            scope = f"{package.language}:{package.root.relative_to(self.root)}"
            if _enabled(settings, "lint") and settings.options.get("lint", {}).get("automatic", True):
                argv = settings.command("lint") or lint.command(package)
                if argv:
                    yield self._register("lint:" + scope, _Action(package, argv), affected)
            if _enabled(settings, "tests"):
                paths = tuple((self.root / name).relative_to(package.root) for name in sorted(affected))
                argv = testing.command(package, settings, paths, completing=event == "completion_requested")
                yield self._register("tests:" + scope, _Action(package, argv), affected)
            if _enabled(settings, "build"):
                always = settings.options.get("build", {}).get("trigger") == "always"
                if always or self._builds.structural(event, self.root, package, affected, _source):
                    argv = settings.command("build") or build.command(package)
                    if argv:
                        yield self._register("build:" + scope, _Action(package, argv), affected)

    def _definitions(self, package: Package) -> tuple[Path, ...]:
        config = self.root / ".cipher" / "feedback.toml"
        return (*package.manifests, config) if config.is_file() else package.manifests

    def _location(self, action: _Action) -> tuple:
        cwd = self.effective_root / action.package.root.relative_to(self.root)
        path = self.effective_root / action.document
        return action.argv, cwd, path, _LANGUAGES[path.suffix], _source(self.root, action.document)

    async def _command(self, package: Package, argv: Command, kind: str = "") -> CheckResult:
        if not argv:
            return CheckResult("unknown", summary="No safe test selection. Configure the test command.")
        if kind == "lint" and lint.writes_files(argv):
            return CheckResult("denied", summary="Run fixes through the ordinary edit approval flow.")
        try:
            if not await self.authorize(argv, package.root, self._definitions(package)):
                return CheckResult("denied")
            output = await self.execute(argv, package.root)
        except FileNotFoundError:
            return CheckResult("unavailable", summary=f"{Path(argv[0]).name} is unavailable in the sandbox.")
        if output.timed_out or output.exit_code is None:
            return CheckResult("unknown", summary="Command did not complete.")
        # A missing runner exits before collecting tests. An ImportError raised
        # by a test, on the other hand, must still be reported as a failure.
        if output.exit_code == 1 and not output.stdout and (module := python_module(argv)):
            error = output.stderr.strip()
            if "\n" not in error and error.endswith(f": No module named {module}"):
                return CheckResult("unavailable", summary=f"Python module {module} is unavailable in the sandbox.")
        if kind == "tests":
            return testing.report(package.language, output, package.root.relative_to(self.root))
        if kind == "lint":
            cwd = self.effective_root / package.root.relative_to(self.root)
            return lint.report(argv, self.effective_root, cwd, output)
        if output.exit_code != 0:
            return CheckResult("failed", summary=(output.stderr or output.stdout)[-1500:])
        return CheckResult("passed")

    async def run(self, check: Check) -> CheckResult:
        action = self._actions.get(check)
        if action is None:
            return CheckResult("unavailable", summary="Cannot read the verification definition.")
        package = action.package
        try:
            if not action.document:
                return await self._command(package, action.argv, check.name.partition(":")[0])
            try:
                grant = await self.authorize(action.argv, package.root, self._definitions(package))
                if not grant:
                    return CheckResult("denied")
                report = await self.servers.diagnostics(*self._location(action), grant=grant)
            except (OSError, TimeoutError, EOFError, LanguageServerError):
                if action.fallback:
                    return await self._command(package, action.fallback)
                raise
            findings = tuple(_diagnostic(action.document, item) for item in report)
            return CheckResult("failed" if any(f.severity == "error" for f in findings) else "passed", findings)
        except (OSError, TimeoutError, EOFError, LanguageServerError):
            return CheckResult("unavailable", summary="The checker or source file is unavailable.")

    async def query(self, action: str, path: str, line: int, column: int) -> str:
        request = SymbolQuery(action=action, path=path, line=line, column=column)
        path_parts(path)
        for check in self.checks("file_changed", frozenset([path])):
            if not check.name.startswith("lsp:"):
                continue
            target = self._actions.get(check)
            if target is None:
                raise ValueError("Cannot read the language server definition.")
            grant = await self.authorize(target.argv, target.package.root, self._definitions(target.package))
            if not grant:
                return "Language server use denied."
            return await self.servers.query(request, *self._location(target), grant=grant)
        raise ValueError("No language server configured for this document.")

    async def close(self) -> None:
        await self.servers.close()
