import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from coding_agent.feedback.execution.processes import ProcessManager


class LaunchTest(unittest.IsolatedAsyncioTestCase):
    async def test_managed_process_runs_in_restricted_directory_with_clean_environment(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            isolated = root / "copy"
            isolated.mkdir()
            (isolated / "marker").write_text("copy")

            class Restricted(ProcessManager):
                def _launch(self, argv, directory):
                    return ["/bin/sh", "-c", 'printf "%s:" "$MODE"; cat marker'], isolated, {"env": {"MODE": "safe"}}

            processes = Restricted(root)
            self.addAsyncCleanup(processes.close)
            child = await processes.start("test", ["/bin/echo", "host"])
            stdout, stderr = await child.communicate()
            self.assertEqual((child.returncode, stdout, stderr), (0, b"safe:copy", b""))
