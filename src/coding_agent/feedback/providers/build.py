"""Recognize changes that need checks beyond the edited file."""

import ast
import hashlib
import re
from collections.abc import Callable
from pathlib import Path

from ..discovery import Package


def command(package: Package) -> tuple[str, ...]:
    if package.language == "python":
        return ("pyright",)
    if package.language == "go":
        return ("go", "build", "-o", "/dev/null", "./...")
    if package.language == "rust":
        return ("cargo", "check")
    for script in ("build", "typecheck"):
        if script in package.scripts:
            return (package.manager, "run", script)
    if package.language == "typescript":
        return ("tsc", "--noEmit")
    return ()


def _interface(text: str, language: str) -> bytes:
    if language == "python":
        signatures = []
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                signatures.append(ast.dump(node))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not node.name.startswith("_") or node.name == "__init__":
                    signatures.append(ast.unparse(node).partition(":\n")[0])
            elif isinstance(node, ast.AnnAssign):
                signatures.append(ast.unparse(node.target) + ":" + ast.unparse(node.annotation))
        text = "\n".join(signatures)
    else:
        # Prefer an extra build over missing a multi-line public declaration.
        markers = {
            "go": r"import\b|(?:func|var|type|const)\s+(?:\([^)]+\)\s+)?[A-Z(]",
            "rust": r"(?:pub|use|mod|extern)\b",
        }
        if not re.search(r"^\s*(?:" + markers.get(language, r"(?:import|export)\b") + ")", text, re.M):
            text = ""
    return hashlib.sha256(text.encode()).digest()


class Changes:
    """Capture signatures before the first edit without launching a build."""

    def __init__(self):
        self._before: dict[str, bytes] = {}

    def structural(
        self, event: str, root: Path, package: Package, files: frozenset[str],
        read: Callable[[Path, str], str],
    ) -> bool:
        if len(files) > 1 or any(root / path in package.manifests for path in files):
            return True
        for path in files:
            try:
                current = _interface(read(root, path), package.language)
            except (OSError, ValueError, SyntaxError, RecursionError):
                return event != "before_mutation"
            if event == "before_mutation":
                self._before.setdefault(path, current)
            elif self._before.get(path) != current:
                return True
        return False
