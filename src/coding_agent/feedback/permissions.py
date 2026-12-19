"""Trust a specific verification invocation outside project-controlled settings."""

import hashlib
import json
import os
import pwd
import shlex
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path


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
              search_path: str | None = None):
        root = root.resolve(strict=True)
        cwd = (root / cwd).resolve(strict=True)
        if not cwd.is_relative_to(root) or not cwd.is_dir() or not argv:
            raise ValueError("Select a verification command inside this workspace.")
        search = search_path or os.pathsep.join(path for path in os.get_exec_path() if os.path.isabs(path))
        executable = shutil.which(str(cwd / argv[0]) if "/" in argv[0] else argv[0], path=search)
        if not executable:
            raise FileNotFoundError("Verification executable unavailable.")
        paths = {root / item for item in definitions}
        # Bind interpreter scripts and configuration arguments, even when the
        # project did not list them as manifests.
        for arg in argv[1:]:
            candidate = cwd / arg
            if not arg.startswith("-") and len(arg) < 256 and candidate.is_file():
                paths.add(candidate)
        paths.add(root / ".cipher/feedback.toml")
        for directory in (cwd, *cwd.parents):
            paths.add(directory / "package.json")
            if directory == root:
                break
        paths.add(Path(executable))
        identity = hashlib.sha256()
        for folder in (() if search_path else (root, cwd)):
            info = folder.stat()
            identity.update(f"{info.st_dev}:{info.st_ino}\n".encode())
        for path in sorted(paths):
            try:
                resolved = path.resolve(strict=True)
                if not resolved.is_file():
                    raise ValueError("Expected a regular verification definition.")
                with resolved.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
            except FileNotFoundError:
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
