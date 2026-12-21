"""Select tests within a package and require positive evidence of execution."""

import ast
import json
import os
import re
from pathlib import Path

from ...microvm_workspace import exportable, read_entry
from ..configuration import Settings
from ..discovery import IGNORED, Package
from ..state import CheckResult, Finding


def _targets(package: Package, paths: tuple[Path, ...]) -> tuple[str, ...]:
    targets = set()
    for path in paths:
        if package.language == "go":
            targets.add("." if path.parent == Path(".") else "./" + str(path.parent))
            continue
        if package.language == "rust":
            if path.parent == Path("tests") and path.suffix == ".rs":
                targets.add(path.stem)
                continue
            return ()
        if package.language == "python":
            names = [f"test_{path.stem}.py", f"{path.stem}_test.py"]
            if path.name.startswith("test_") or path.name.endswith("_test.py"):
                names = [path.name]
        else:
            names = [f"{path.stem}.{kind}{path.suffix}" for kind in ("test", "spec")]
            if path.stem.endswith((".test", ".spec")):
                names = [path.name]
        matches = {
            str(directory / name)
            for directory in (path.parent, Path("tests"), Path("backend/tests"), Path("__tests__"))
            for name in names if (package.root / directory / name).is_file()
        }
        if not matches:
            return ()
        targets.update("./" + name if name.startswith("-") else name for name in matches)
    return tuple(sorted(targets))


def _unittest_module(source: str) -> bool:
    """Require a real TestCase and reject pytest-style tests in the same file."""
    bases = set()
    found = False
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import) and any(n.name == "unittest" and not n.asname for n in node.names):
            bases.add("unittest.TestCase")
        elif isinstance(node, ast.ImportFrom) and node.module == "unittest" and not node.level:
            bases.update(n.asname or n.name for n in node.names if n.name == "TestCase")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            return False
        elif isinstance(node, ast.ClassDef):
            if not any(ast.unparse(base) in bases for base in node.bases):
                if node.name.startswith("Test"):
                    return False
                continue
            found |= any(isinstance(item, ast.FunctionDef) and item.name.startswith("test") for item in node.body)
    return found


def _unittest_command(root: Path, targets: tuple[str, ...], settings: Settings) -> tuple[str, ...]:
    """Only switch runners for a small, unambiguous, flat tests/ suite."""
    # Discovery accepts one pattern. Never widen a targeted check to a forbidden full run.
    if len(targets) > 1 and settings.full_suite == "never":
        return ()
    if (root / "tests").is_symlink() or not (root / "tests").is_dir():
        return ()
    suite = set()
    remaining = 512 * 1024
    entries = 1024
    try:
        for folder, dirs, names, directory in os.fwalk(root, follow_symlinks=False):
            relative = Path(folder).relative_to(root)
            dirs[:] = [d for d in dirs if d not in IGNORED and exportable((*relative.parts, d))]
            entries -= len(dirs) + len(names)
            if entries < 0:
                return ()
            for name in names:
                if name in {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "conftest.py"}:
                    return ()
                test = name.endswith(".py") and (name.startswith("test") or name.endswith("_test.py"))
                if not test and name not in {"pyproject.toml", "setup.cfg", "tox.ini", "requirements.txt", "uv.lock"}:
                    continue
                entry = read_entry(directory, name, limit=min(remaining, 128 * 1024))
                if not entry or entry.kind != "file" or b"pytest" in entry.data.lower():
                    return ()
                remaining -= len(entry.data)
                if test:
                    if relative != Path("tests") or not re.fullmatch(r"test\w*\.py", name):
                        return ()
                    if not _unittest_module(entry.data.decode()):
                        return ()
                    suite.add(str(relative / name))
    except (OSError, ValueError, SyntaxError, RecursionError):
        return ()
    discover = ("python", "-m", "unittest", "discover", "-s", "tests")
    if len(targets) == 1 and targets[0] in suite:
        return (*discover, "-p", Path(targets[0]).name)
    if suite and (not targets or set(targets) == suite):
        return discover
    return ()


def command(package: Package, settings: Settings, paths: tuple[Path, ...], *, completing: bool) -> tuple[str, ...]:
    configured = settings.command("tests")
    if configured:
        return configured
    strategy = "full" if completing and settings.full_suite == "always" else settings.strategy
    targets = _targets(package, paths) if strategy == "targeted" else ()
    if strategy == "integration":
        if package.language == "rust":
            return ("cargo", "test", "--tests")
        if "test:integration" in package.scripts:
            return (package.manager, "run", "test:integration")
        if (package.root / "tests/integration").is_dir() and package.language != "go":
            targets = ("tests/integration",)
    if not targets and settings.full_suite == "never":
        return ()
    if package.language == "python":
        if unittest_command := _unittest_command(package.root, targets, settings):
            return unittest_command
        return ("python", "-m", "pytest", "-q", "-p", "no:cacheprovider", *targets)
    if package.language == "go":
        return ("go", "test", "-json", *(targets or ("./...",)))
    if package.language == "rust":
        return ("cargo", "test", *(arg for name in targets for arg in ("--test", name)))
    if package.manager == "bun" and "test" not in package.scripts:
        return ("bun", "test", *targets)
    if "test" not in package.scripts:
        return ()
    separator = ("--",) if package.manager == "npm" and targets else ()
    return (package.manager, "run", "test", *separator, *targets)


def _counts(passed: int, failed: int, skipped: int, findings: tuple[Finding, ...] = ()) -> CheckResult:
    summary = f"{passed} passed, {failed} failed, {skipped} skipped."
    if failed or findings:
        return CheckResult("failed", findings, summary)
    if not passed:
        return CheckResult("unknown", summary="No tests executed. " + summary)
    return CheckResult("passed", summary=summary)


def _python(text: str, exit_code: int, prefix: Path) -> CheckResult | None:
    if exit_code == 5 or re.search(r"^no tests ran\b", text, re.M):
        return CheckResult("unknown", summary="No tests discovered.")
    unittest = re.search(r"^Ran (\d+) tests? in [\d.]+s\s+(OK|FAILED)(?: \(([^)]+)\))?\s*$", text, re.M)
    if unittest:
        totals = {key: int(n) for key, n in re.findall(r"([a-z]+(?: [a-z]+)?)=(\d+)", unittest[3] or "")}
        skipped = totals.get("skipped", 0) + totals.get("expected failures", 0)
        failed = sum(totals.get(label, 0) for label in ("failures", "errors", "unexpected successes"))
        findings = []
        if unittest[2] == "FAILED":
            failed = max(1, failed)
            for section in re.split(r"^={10,}\n", text, flags=re.M):
                if failure := re.match(r"(FAIL|ERROR|UNEXPECTED SUCCESS): (.+)", section):
                    parts = re.split(r"^-{10,}\n", section, flags=re.M)
                    traceback = parts[1].strip().splitlines() if len(parts) > 1 and failure[1] != "UNEXPECTED SUCCESS" else []
                    detail = traceback[-1][:1000] if traceback else failure[1]
                    findings.append(Finding(str(prefix), detail, "unittest", symbol=failure[2]))
        return _counts(max(0, int(unittest[1]) - skipped - failed), failed, skipped, tuple(findings))
    summaries = re.findall(r"^=*\s*((?:\d+ [a-z]+(?:, )?)+) in [\d.]+s", text, re.M)
    if not summaries:
        return None
    counts = {label: int(count) for count, label in re.findall(r"(\d+) ([a-z]+)", summaries[-1])}
    findings = []
    for identity, detail in re.findall(r"^(?:FAILED|ERROR) ([^\n]+?) - (.+)$", text, re.M):
        path, _, symbol = identity.partition("::")
        findings.append(Finding(str(prefix / path), detail, "pytest", symbol=symbol))
    failed = sum(counts.get(name, 0) for name in ("failed", "error", "errors"))
    return _counts(counts.get("passed", 0), failed, counts.get("skipped", 0), tuple(findings))


def _web(text: str, prefix: Path) -> CheckResult | None:
    if text.lstrip().startswith("{"):
        try:
            report = json.loads(text)
            return _counts(int(report["numPassedTests"]), int(report["numFailedTests"]),
                           int(report.get("numPendingTests", 0)))
        except (ValueError, TypeError, KeyError):
            pass  # Try console summaries when the test runner also wrote logs.
    findings = []
    detail = ""
    counts = {}
    for raw in text.splitlines():
        row = raw.strip()
        if row.startswith(("error:", "Expected:", "AssertionError:")):
            detail = row[:1000]
        if match := re.match(r"(?:\(fail\)|FAIL|×|✕|●)\s+(.+)", row):
            symbol = match[1]
            if row.startswith("(fail)"):
                symbol = re.sub(r"\s+\[\d+(?:\.\d+)?m?s\]$", "", symbol)
            findings.append(Finding(str(prefix), detail or symbol, "test", symbol=symbol))
            detail = ""
        if row.startswith(("Tests:", "Tests ")):
            counts.update({label: int(n) for n, label in re.findall(r"(\d+) (passed|failed|skipped)\b", row)})
        elif match := re.fullmatch(r"(\d+) (pass|fail|skip)", row):
            label = {"pass": "passed", "fail": "failed", "skip": "skipped"}[match[2]]
            counts[label] = int(match[1])
        elif match := re.fullmatch(r"# (pass|fail|skipped) (\d+)", row):
            label = {"pass": "passed", "fail": "failed", "skipped": "skipped"}[match[1]]
            counts[label] = int(match[2])
    if counts or findings:
        return _counts(counts.get("passed", 0), counts.get("failed", 0), counts.get("skipped", 0), tuple(findings))
    return None


def _go(text: str, prefix: Path) -> CheckResult:
    statuses = {}
    logs = {}
    parents = set()
    for row in text.splitlines():
        if not row.startswith("{"):
            continue
        try:
            event = json.loads(row)
        except ValueError:
            continue
        name, package = event.get("Test"), event.get("Package")
        if not name or not package:
            continue
        identity = f"{package}.{name}"
        if "/" in name:
            parents.add(f"{package}.{name.rsplit('/', 1)[0]}")
        if event["Action"] in ("pass", "fail", "skip"):
            statuses[identity] = event["Action"]
        elif event["Action"] == "output":
            message = event["Output"].strip()
            if message and not message.startswith(("===", "---")):
                logs[identity] = message[:1000]
    leaves = {k: v for k, v in statuses.items() if k not in parents}
    failures = tuple(
        Finding(str(prefix), logs.get(test, "Test failed"), "go test", symbol=test)
        for test, status in leaves.items() if status == "fail"
    )
    return _counts(sum(v == "pass" for v in leaves.values()), len(failures),
                   sum(v == "skip" for v in leaves.values()), failures)


def _rust(text: str, prefix: Path) -> CheckResult | None:
    runs = re.findall(r"^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored;", text, re.M)
    if not runs:
        return None
    passed, failed, skipped = (sum(map(int, counts)) for counts in zip(*runs))
    failures = tuple(Finding(str(prefix), "Test failed", "cargo test", symbol=name)
                     for name in re.findall(r"^test (.+) \.\.\. FAILED$", text, re.M))
    return _counts(passed, failed, skipped, failures)


def report(language: str, output, prefix: Path) -> CheckResult:
    text = re.sub(r"\x1b\[[0-9;]*m", "", output.stdout + "\n" + output.stderr)
    result = None
    if language == "python":
        result = _python(text, output.exit_code, prefix)
    elif language in {"javascript", "typescript"}:
        result = _web(text, prefix)
    elif language == "go":
        result = _go(text, prefix)
    elif language == "rust":
        result = _rust(text, prefix)
    if output.exit_code and (not result or result.status != "failed") and not (
        language == "python" and output.exit_code == 5
    ):
        return CheckResult("failed", summary=text.strip()[-1500:])
    return result or CheckResult("unknown", summary="No executed tests confirmed.")
