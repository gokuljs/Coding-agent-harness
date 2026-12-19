"""Read project lint reports without applying their suggested edits."""

import json
from pathlib import Path

from ..discovery import Package
from ..state import CheckResult, Finding


def command(package: Package) -> tuple[str, ...]:
    if package.language == "python":
        return ("ruff", "check", "--no-fix", "--no-cache", "--output-format=json", ".")
    return ()


def writes_files(argv: tuple[str, ...]) -> bool:
    return any(arg.partition("=")[0] in {"--fix", "--fix-only", "--write", "--apply", "format"} for arg in argv)


def _path(name: str, root: Path, cwd: Path) -> str:
    path = cwd / name
    if ".." in path.parts or not path.is_relative_to(root):
        return "<outside workspace>"
    return str(path.relative_to(root))


def _parse(tool: str, root: Path, cwd: Path, text: str):
    if tool == "ruff":
        for item in json.loads(text):
            point = item["location"]
            yield Finding(_path(item["filename"], root, cwd), item["message"], item["code"] or "",
                          point["row"], point["column"])


def report(argv: tuple[str, ...], root: Path, cwd: Path, output) -> CheckResult:
    failed = output.exit_code != 0
    try:
        findings = tuple(dict.fromkeys(_parse(Path(argv[0]).name, root, cwd, output.stdout)))
    except (ValueError, KeyError, TypeError):
        findings = ()
        if not failed:
            return CheckResult("unknown", summary="Could not read the lint report.")
    if failed and not findings:
        return CheckResult("failed", summary=(output.stderr or output.stdout)[-1500:])
    if output.truncated and not failed:
        return CheckResult("unknown", findings, "Incomplete lint report.")
    blocking = failed or any(item.severity == "error" for item in findings)
    return CheckResult("failed" if blocking else "passed", findings)
