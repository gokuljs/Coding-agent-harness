"""Run an approved check on a disposable copy. Never publish checker writes."""

import os
import shutil
from contextlib import ExitStack
from pathlib import Path

from ..native_sandbox import NativeSandbox
from ..task_workspace import TaskWorkspace
from .execution.processes import ProcessManager


class LocalChecks(ProcessManager):
    def __init__(self, source: Path, *, dependencies):
        self.source = source
        with ExitStack() as resources:
            self.work = TaskWorkspace(source, dependencies=dependencies)
            resources.callback(self.work.close)
            super().__init__(self.work.path)
            self.sandbox = NativeSandbox(self.root)
            resources.callback(self.sandbox.close)
            self.resources = resources.pop_all()

    def _launch(self, argv, directory):
        # Use the exact executable selected by VerificationCommand.local, even
        # when the sandbox's smaller PATH would have selected a different one.
        def translate(arg):
            path = Path(arg)
            if path.is_relative_to(self.source):
                return str(self.root / path.relative_to(self.source))
            return arg

        search = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
        executable = argv[0] if "/" in argv[0] else shutil.which(argv[0], path=search)
        if not executable:
            raise FileNotFoundError("Verification executable unavailable.")
        return self.sandbox.launch([translate(executable), *map(translate, argv[1:])], directory)

    async def close(self):
        try:
            await super().close()
        finally:
            self.resources.close()
