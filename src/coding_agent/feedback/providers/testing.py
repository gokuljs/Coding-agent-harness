"""Select tests within a package and require positive evidence of execution."""

from pathlib import Path

from ..configuration import Settings
from ..discovery import Package
from ..state import CheckResult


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


def report(language: str, output) -> CheckResult:
    if output.exit_code:
        return CheckResult("failed", summary=(output.stderr or output.stdout)[-1500:])
    return CheckResult("unknown", summary="No executed tests confirmed.")
