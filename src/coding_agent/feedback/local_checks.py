"""Run an approved check on a disposable copy. Never publish checker writes."""

import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

from ..native_sandbox import NativeSandbox
from ..task_workspace import TaskWorkspace
from .execution.processes import ProcessManager


# Only this isolated interpreter runs before approval. Never import project code
# or execute the candidate to find out whether it is visible in the sandbox.
_WHICH = """
import os, shutil, sys
name = sys.argv[1]
path = shutil.which(name, path=".venv/bin") or shutil.which(name)
if not path and name == 'python':
    path = sys.executable
if path:
    sys.stdout.buffer.write(os.fsencode(path))
"""


class LocalChecks(ProcessManager):
    def __init__(self, source: Path, *, dependencies):
        self.source = source
        self._executables: dict[str, str] = {}
        with ExitStack() as resources:
            self.work = TaskWorkspace(source, dependencies=dependencies)
            resources.callback(self.work.close)
            super().__init__(self.work.path)
            self.sandbox = NativeSandbox(self.root)
            resources.callback(self.sandbox.close)
            self.resources = resources.pop_all()

    def locate(self, name: str, cwd: Path, packages: dict[Path, Path]) -> None:
        """Look up the tool in the same isolated filesystem used by the check."""
        if "/" in name:
            return
        directory = self.root
        # The sandbox starts empty. Only copy dependencies for discovery if a
        # project-local candidate exists. Launch still refreshes after approval.
        venv = cwd / ".venv"
        if (packages.get(venv, venv) / "bin" / name).is_file():
            directory = self.work.prepare() / cwd.relative_to(self.source)
        cmd, directory, opts = self.sandbox.launch([sys._base_executable, "-IS", "-c", _WHICH, name], directory)
        result = subprocess.run(cmd, cwd=directory, **opts, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=8)
        if result.returncode or not result.stdout:
            raise FileNotFoundError("Verification executable unavailable.")
        self._executables[name] = os.fsdecode(result.stdout)

    def resolve(self, argv):
        """Use the same executable for approval, rechecking and launch."""
        return (self._executables.get(argv[0], argv[0]), *argv[1:])

    def _launch(self, argv, directory):
        def translate(arg):
            path = Path(arg)
            if path.is_relative_to(self.source):
                return str(self.root / path.relative_to(self.source))
            return arg

        return self.sandbox.launch([translate(arg) for arg in self.resolve(argv)], directory)

    async def close(self):
        try:
            await super().close()
        finally:
            self.resources.close()
