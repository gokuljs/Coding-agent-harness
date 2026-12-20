"""Trust a specific verification invocation outside project-controlled settings."""

import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from importlib.machinery import all_suffixes
from pathlib import Path

_CONFIGS = {
    "package.json", "tsconfig.json", "biome.json", "bunfig.toml", "pytest.ini", "conftest.py",
    "pyproject.toml", "setup.cfg", "tox.ini", "ruff.toml", ".ruff.toml", "pyrightconfig.json",
    "go.mod", "go.work", ".golangci.yml", ".golangci.yaml", "Cargo.toml", "build.rs", "Makefile",
}
_CONFIG_PREFIXES = ("eslint.config.", ".eslintrc.", "jest.config.", "vite.config.", "vitest.config.",
                    "playwright.config.")


def _script_words(manifest: Path) -> Iterable[str]:
    # Inspect lifecycle hooks and nested package scripts without invoking a shell.
    with manifest.open("rb") as stream:
        data = json.loads(stream.read(2 * 1024 * 1024))
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return
    for script in scripts.values():
        if isinstance(script, str):
            lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            for token in lexer:
                yield token
                if token.replace("-", "_").isidentifier():
                    yield f"node_modules/.bin/{token}"


def _python_module_inputs(cwd: Path, argv: Sequence[str]) -> Iterable[Path]:
    """Track local -m entry points without importing the package or running Python."""
    if not argv or not re.fullmatch(r"(?:pythonw?|pypy)[0-9.]*[dt]*", Path(argv[0]).name):
        return
    options = iter(argv[1:])
    for option in options:
        if not option.startswith("-") or option in ("-", "--") or option.startswith("-c"):
            return
        if option in ("-W", "-X", "--check-hash-based-pycs"):
            next(options, None)
            continue
        match = re.fullmatch(r"-[bBdEiIOPqRsStuvVx]*m(.*)", option)
        if not match:
            continue
        module = match[1] or next(options, "")
        parts = module.split(".")
        # Bound the number of candidate paths derived from a single argument.
        if len(parts) > 128 or "/" in module or "\\" in module or not all(parts):
            raise ValueError("Expected a dotted Python module name.")
        # Include absent candidates so a new module shadowing an installed
        # checker also invalidates an in-flight run and its approval.
        path = cwd
        suffixes = all_suffixes()
        for part in parts:
            path /= part
            for suffix in suffixes:
                yield path.with_suffix(suffix)
                yield path / ("__init__" + suffix)
        for suffix in suffixes:
            yield path / ("__main__" + suffix)
        return


def project_inputs(root: Path, cwd: Path, argv: Sequence[str], definitions: Iterable[Path]) -> set[Path]:
    """Find file arguments and implicit settings again at each approval and launch."""
    paths = {root / item for item in definitions}
    paths.add(root / ".cipher/feedback.toml")
    for directory in (cwd, *cwd.parents):
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name in _CONFIGS or entry.name.startswith(_CONFIG_PREFIXES):
                    paths.add(directory / entry.name)
        if directory == root:
            break

    def include(directory: Path, words: Iterable[str]) -> None:
        for word in words:
            value = word.partition("=")[2] if word.startswith("-") else word
            if not value or len(value) >= 4096:
                continue
            candidate = directory / value
            if os.path.isfile(candidate):
                paths.add(candidate)

    include(cwd, argv[1:])
    paths.update(_python_module_inputs(cwd, argv))
    if argv and Path(argv[0]).name in {"npm", "bun", "pnpm", "yarn"}:
        for manifest in tuple(paths):
            if manifest.name == "package.json" and manifest.is_file():
                if not manifest.resolve().is_relative_to(root):
                    raise ValueError("Package manifest outside workspace.")
                include(manifest.parent, _script_words(manifest))
    if any(not path.resolve().is_relative_to(root) for path in paths):
        raise ValueError("Verification definition outside workspace.")
    return paths


@dataclass(frozen=True)
class VerificationCommand:
    workspace: str
    argv: tuple[str, ...]
    cwd: str
    environment: str
    image_version: str
    definition_digest: str

    @property
    def fingerprint(self) -> str:
        encoded = json.dumps(asdict(self), sort_keys=True).encode()
        return hashlib.sha256(encoded).hexdigest()

    @property
    def preview(self) -> str:
        image = f" · image {self.image_version}" if self.image_version else ""
        return (
            f"{self.environment}{image}\nWorkspace {self.workspace}\nDirectory {self.cwd}\n"
            f"{shlex.join(self.argv)}\nDefinition {self.definition_digest[:16]}"
        )

    @classmethod
    def local(cls, root: Path, argv: Sequence[str], cwd: Path, definitions: Iterable[Path] = (), *,
              search_path: str | None = None, packages: dict[Path, Path] | None = None):
        root = root.resolve(strict=True)
        cwd = (root / cwd).resolve(strict=True)
        if not cwd.is_relative_to(root) or not cwd.is_dir() or not argv:
            raise ValueError("Select a verification command inside this workspace.")
        search = search_path or os.pathsep.join(path for path in os.get_exec_path() if os.path.isabs(path))
        def installed(path: Path) -> Path:
            if packages and ".." not in path.parts:
                for parent in path.parents:
                    if parent in packages:
                        return packages[parent] / path.relative_to(parent)
            return path

        if "/" in argv[0]:
            executable = cwd / argv[0]
        else:
            found = shutil.which(argv[0], path=search)
            if not found:
                raise FileNotFoundError("Verification executable unavailable.")
            executable = Path(found)
        if not shutil.which(str(installed(executable))):
            raise FileNotFoundError("Verification executable unavailable.")
        paths = project_inputs(root, cwd, argv, definitions)
        paths.add(executable)
        identity = hashlib.sha256()
        for folder in (() if search_path else (root, cwd)):
            info = folder.stat()
            identity.update(f"{info.st_dev}:{info.st_ino}\n".encode())
        for path in sorted(paths):
            try:
                resolved = installed(path).resolve(strict=True)
                if not resolved.is_file():
                    raise ValueError("Expected a regular verification definition.")
                with resolved.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                # Keep the fingerprint stable across fresh copies of identical
                # packages while still hashing the exact executable being used.
                for original, private in (packages or {}).items():
                    if resolved.is_relative_to(private):
                        resolved = original / resolved.relative_to(private)
                        break
            except (FileNotFoundError, NotADirectoryError):
                resolved = path
                digest = "missing"
            identity.update(json.dumps([str(path), str(resolved), digest]).encode())
        return cls(str(root), tuple(argv), str(cwd), "local", "", identity.hexdigest())


class TrustStore:
    """Use the OS account directory, even if checkout settings override HOME."""

    def __init__(self, directory: Path | None = None):
        self.directory = directory or Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/cipher/trust"

    def _folder(self, workspace: str) -> Path:
        path = self.directory.resolve() / hashlib.sha256(workspace.encode()).hexdigest()
        if path.is_symlink() or path.is_relative_to(Path(workspace).resolve()):
            raise ValueError("Verification grants must stay outside the workspace.")
        return path

    def trusted(self, command: VerificationCommand) -> bool:
        path = self._folder(command.workspace) / command.fingerprint
        return not path.is_symlink() and path.is_file()

    def grant(self, command: VerificationCommand) -> None:
        folder = self._folder(command.workspace)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(folder / command.fingerprint, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if self.trusted(command):
                return
            raise
        with os.fdopen(fd, "w") as stream:
            # Do not write arguments or configuration contents into the trust store.
            json.dump([command.argv[0], command.cwd, command.environment, command.image_version], stream)

    def review(self, workspace: Path, argument: str = "") -> str:
        folder = self._folder(str(workspace.resolve()))
        entries = sorted(
            path for path in folder.glob("?" * 64)
            if not path.is_symlink() and path.is_file() and all(c in "0123456789abcdef" for c in path.name)
        )
        if argument:
            action, _, key = argument.partition(" ")
            matches = [path for path in entries if path.name.startswith(key)]
            if action != "revoke" or len(key) != 12 or len(matches) != 1:
                raise ValueError("Use /trust to find a grant, then /trust revoke <id>.")
            matches[0].unlink()
            return f"Revoked {key}. This command will require approval again."
        if not entries:
            return "No trusted verification commands for this workspace."
        lines = ["Trusted verification commands · /trust revoke <id>"]
        for path in entries:
            executable, cwd, environment, image = json.loads(path.read_text())
            target = f"{environment} · {image}" if image else environment
            lines.append(f"{path.name[:12]}  {executable} · {cwd} · {target}")
        return "\n".join(lines)
