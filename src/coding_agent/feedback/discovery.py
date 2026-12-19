"""Find package boundaries and verification hints without invoking project tools."""

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

IGNORED = frozenset({
    ".git", ".venv", "node_modules", "target", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".next", ".tox", ".cipher-runtime",
})
_MANIFESTS = {
    "pyproject.toml", "uv.lock", "requirements.txt", "pytest.ini", "ruff.toml",
    "pyrightconfig.json", "package.json", "tsconfig.json", "bun.lock", "bun.lockb",
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "playwright.config.ts",
    "eslint.config.js", "eslint.config.mjs", "biome.json", "go.mod", "go.sum",
    "go.work", "Cargo.toml", "Cargo.lock", "Makefile",
}


@dataclass(frozen=True)
class Package:
    root: Path
    language: str
    manifests: tuple[Path, ...]
    scripts: dict[str, str]
    manager: str


def _scripts(directory: int) -> dict[str, str]:
    try:
        fd = os.open("package.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            data = json.loads(stream.read(2 * 1024 * 1024))
        scripts = data.get("scripts") if isinstance(data, dict) else None
        if isinstance(scripts, dict):
            return {k: v for k, v in scripts.items() if isinstance(v, str)}
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def discover(root: Path) -> tuple[Package, ...]:
    packages = []
    for path, dirs, files, directory in os.fwalk(root.resolve(), follow_symlinks=False):
        dirs[:] = sorted(set(dirs) - IGNORED)
        folder = Path(path)
        names = set()
        for name in _MANIFESTS.intersection(files):
            try:
                if stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                    names.add(name)
            except FileNotFoundError:
                continue
        manifests = tuple(folder / name for name in sorted(names))
        if names & {"pyproject.toml", "requirements.txt", "uv.lock", "pytest.ini"}:
            packages.append(Package(folder, "python", manifests, {}, "uv" if "uv.lock" in names else "pip"))
        if names & {"package.json", "tsconfig.json"}:
            language = "typescript" if "tsconfig.json" in names else "javascript"
            managers = {"bun.lock": "bun", "bun.lockb": "bun", "pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn"}
            manager = next((value for lock, value in managers.items() if lock in names), "npm")
            scripts = _scripts(directory) if "package.json" in names else {}
            packages.append(Package(folder, language, manifests, scripts, manager))
        if "go.mod" in names:
            packages.append(Package(folder, "go", manifests, {}, "go"))
        if "Cargo.toml" in names:
            packages.append(Package(folder, "rust", manifests, {}, "cargo"))
    return tuple(packages)
