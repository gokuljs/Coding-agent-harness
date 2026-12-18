from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coding_agent.tools import WorkspaceToolError, WorkspaceTools


class MemoryToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_edits_cannot_replace_memory_or_create_new_files_in_it(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tools = WorkspaceTools(root)
        for path in (".cipher/memory", "./.CIPHER/Memory/topic.md", "other/.cipher/memory/file"):
            with self.subTest(path=path), self.assertRaisesRegex(WorkspaceToolError, "/memory"):
                await tools.prepare("write", {"path": path, "content": "bypass review"})
        self.assertEqual(list(root.iterdir()), [])

        index = root / ".cipher" / "memory" / "MEMORY.md"
        index.parent.mkdir(parents=True)
        index.write_text("Manual Markdown\n")
        for tool, fields in (
            ("write", {"content": "replacement"}),
            ("edit", {"old_text": "Manual", "new_text": "Changed"}),
        ):
            with self.subTest(tool=tool), self.assertRaisesRegex(WorkspaceToolError, "/memory"):
                await tools.prepare(tool, {"path": ".cipher/./memory//MEMORY.md", **fields})
        self.assertEqual(index.read_text(), "Manual Markdown\n")
        write = await tools.prepare("write", {"path": ".cipher/memory.md", "content": "ordinary"})
        self.assertIsNotNone(write.approval)
        await write.execute()
        self.assertEqual((root / ".cipher/memory.md").read_text(), "ordinary")
        bash = await tools.prepare("bash", {"command": "ls .cipher/memory"})
        self.assertIn("ls .cipher/memory", bash.approval)
