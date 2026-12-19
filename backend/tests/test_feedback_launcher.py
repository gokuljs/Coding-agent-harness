import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class LauncherTests(unittest.TestCase):
    def test_browser_extra_is_opt_in_and_survives_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copyfile(Path(__file__).resolve().parents[2] / "start.sh", root / "start.sh")
            (root / ".env").touch()
            for name in ("uv", "bun"):
                program = root / name
                program.write_text('#!/bin/sh\necho "$@"\n')
                program.chmod(0o700)
            for enabled in ("0", "1"):
                output = subprocess.check_output(
                    ["bash", str(root / "start.sh"), "--help"], text=True,
                    env={"PATH": directory + os.pathsep + os.defpath, "CIPHER_BUN": str(root / "bun"),
                         "CIPHER_BROWSER": enabled},
                )
                self.assertIn("sync --project", output)
                self.assertEqual("--extra browser" in output, enabled == "1")
