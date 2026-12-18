from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from coding_agent.memory import ProjectMemory
from coding_agent.microvm import MicroVMTools
from coding_agent.microvm_workspace import FileEntry, collect_workspace


class MemorySandboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_approval_and_apply_preserve_each_others_changes(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / ".gitignore").write_text(".cipher/memory/\n")
        index = root / ".cipher" / "memory" / "MEMORY.md"
        index.parent.mkdir(parents=True)
        index.write_text("Private local notes\n")
        code = root / "main.py"
        code.write_text("original\n")
        vm = MicroVMTools(root, "us-east-1", "fixture", "1")
        vm.baseline = collect_workspace(root)
        self.assertNotIn(".cipher/memory/MEMORY.md", [f["path"] for f in vm.baseline])
        snapshot = [
            *[f for f in vm.baseline if f["path"] != "main.py"],
            FileEntry("file", 0o644, b"guest change\n").wire("main.py"),
            FileEntry("file", 0o644, b"guest memory\n").wire(".cipher/memory/MEMORY.md"),
        ]
        vm.active_workspace = AsyncMock()
        vm._send = AsyncMock(return_value={"files": snapshot})
        memory = ProjectMemory(root, 2000, len)
        generate = AsyncMock(return_value='[{"topic":"commands","key":"Tests","text":"make test"}]')
        await memory.extract("Use make test", generate)
        decide = AsyncMock(return_value="approved")
        self.assertTrue(await memory.review(decide))
        self.assertNotIn("main.py", decide.await_args.args[1])
        self.assertEqual(code.read_text(), "original\n")
        self.assertIn("Private local notes", memory.index())
        self.assertIn("make test", memory.index())
        saved = index.read_bytes()
        patch = await vm.review_patch()
        self.assertIsNotNone(patch)
        self.assertIn("guest change", patch.preview)
        self.assertNotIn("memory", patch.preview)
        await patch.apply()
        self.assertEqual(code.read_text(), "guest change\n")
        self.assertEqual(index.read_bytes(), saved)
        self.assertNotIn(".cipher/memory/MEMORY.md", [f["path"] for f in vm.baseline])
        self.assertIsNone(await vm.review_patch())
