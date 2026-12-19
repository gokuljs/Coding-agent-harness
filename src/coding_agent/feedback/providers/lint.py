"""Read project lint reports without applying their suggested edits."""

import json
from pathlib import Path

from ..discovery import Package
from ..state import CheckResult, Finding


def command(package: Package) -> tuple[str, ...]:
    if package.language == "rust":
        return ("cargo", "clippy", "--message-format=json")
    if package.language == "go":
        return ("golangci-lint", "run", "--output.json.path=stdout", "--output.text.path=stderr",
                "--show-stats=false", "./...")
    if package.language == "python":
        return ("ruff", "check", "--no-fix", "--no-cache", "--output-format=json", ".")
    if package.language in {"javascript", "typescript"}:
        biome = any(path.name in {"biome.json", "biome.jsonc"} for path in package.manifests)
        tool = "biome" if biome else "eslint"
        binary = f"node_modules/.bin/{tool}"
        executable = binary if (package.root / binary).is_file() else tool
        if biome:
            return (executable, "lint", "--reporter=json", ".")
        return (executable, "--format", "json", ".")
    return ()


def writes_files(argv: tuple[str, ...]) -> bool:
    return any(arg.partition("=")[0] in {"--fix", "--fix-only", "--write", "--apply", "format"} for arg in argv)


def _path(name: str, root: Path, cwd: Path) -> str:
    path = cwd / name
    if ".." in path.parts or not path.is_relative_to(root):
        return "<outside workspace>"
    return str(path.relative_to(root))


def _parse(tool: str, root: Path, cwd: Path, text: str):
    if tool == "cargo":
        for row in text.splitlines():
            record = json.loads(row)
            if record["reason"] != "compiler-message":
                continue
            diagnostic = record["message"]
            if diagnostic["level"] not in {"error", "warning"}:
                continue
            span = next((s for s in diagnostic["spans"] if s["is_primary"]), None)
            if span:
                code = (diagnostic.get("code") or {}).get("code", "")
                yield Finding(_path(span["file_name"], root, cwd), diagnostic["message"], code,
                              span["line_start"], span["column_start"], diagnostic["level"])
    elif tool == "golangci-lint":
        for issue in json.loads(text)["Issues"] or []:
            point = issue["Pos"]
            yield Finding(_path(point["Filename"], root, cwd), issue["Text"], issue["FromLinter"],
                          point["Line"], point["Column"],
                          "warning" if issue.get("Severity") == "warning" else "error")
    elif tool == "eslint":
        for item in json.loads(text):
            path = _path(item["filePath"], root, cwd)
            for issue in item["messages"]:
                yield Finding(path, issue["message"], issue.get("ruleId") or "",
                              issue.get("line", 0), issue.get("column", 0),
                              "error" if issue.get("severity", 2) == 2 else "warning")
    elif tool == "biome":
        for issue in json.loads(text)["diagnostics"]:
            location = issue["location"]
            name = location["path"]["file"]
            line = column = 0
            if location.get("sourceCode") and location.get("span"):
                prefix = location["sourceCode"].encode()[:location["span"][0]].decode("utf-8")
                line = prefix.count("\n") + 1
                column = len(prefix.rpartition("\n")[2]) + 1
            severity = "error" if issue["severity"] in {"error", "fatal"} else "warning"
            yield Finding(_path(name, root, cwd), issue["description"], issue["category"], line, column, severity)
    elif tool == "ruff":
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
