from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_agent.microvm_patch import PatchConflict, build_memory_patch, build_patch
from coding_agent.microvm_workspace import FileEntry, WorkspaceError


def entry(path: str, data: bytes, mode: int = 0o644, kind: str = "file") -> dict[str, object]:
    return {"path": path, "kind": kind, "mode": mode, "data": base64.b64encode(data).decode("ascii")}


class PatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_review_is_immutable_and_apply_preserves_binary_data_and_mode(self) -> None:
        (self.root / "edit").write_bytes(b"before\n")
        (self.root / "remove").write_bytes(b"delete me\n")
        after = [entry("edit", b"after\n"), entry("new/cmd", b"binary\x00", 0o755)]
        reviewed = build_patch([entry("edit", b"before\n"), entry("remove", b"delete me\n")], after)
        after[0]["data"] = base64.b64encode(b"unreviewed").decode("ascii")
        self.assertIn("-before", reviewed.preview)
        self.assertIn("+after", reviewed.preview)
        self.assertIn("Binary", reviewed.preview)
        reviewed.apply(self.root)
        self.assertEqual((self.root / "edit").read_bytes(), b"after\n")
        self.assertFalse((self.root / "remove").exists())
        self.assertEqual((self.root / "new/cmd").read_bytes(), b"binary\x00")
        self.assertTrue((self.root / "new/cmd").stat().st_mode & 0o100)

    def test_review_distinguishes_control_characters_from_literal_escapes(self) -> None:
        reviewed = build_patch([entry("x", b"\\x1b\\n")], [entry("x", b"\x1b\n")])
        self.assertIn("Control characters", reviewed.preview)
        self.assertIn(r"-\\x1b", reviewed.preview)
        self.assertIn(r"+\x1b", reviewed.preview)

    def test_conflict_prevents_all_writes(self) -> None:
        (self.root / "a").write_bytes(b"first")
        (self.root / "b").write_bytes(b"local edit")
        reviewed = build_patch([entry("a", b"first"), entry("b", b"base")],
                               [entry("a", b"updated"), entry("b", b"updated")])
        with self.assertRaises(PatchConflict):
            reviewed.apply(self.root)
        self.assertEqual((self.root / "a").read_bytes(), b"first")
        self.assertEqual((self.root / "b").read_bytes(), b"local edit")

    def test_failed_apply_rolls_back_previous_write_and_created_directory(self) -> None:
        (self.root / "a").write_bytes(b"first")
        reviewed = build_patch([entry("a", b"first")], [entry("a", b"second"), entry("new/b", b"created")])
        replace = os.replace

        def fail_new(src, dst, **kwargs):
            if dst == "b":
                raise OSError("simulated write failure")
            return replace(src, dst, **kwargs)

        with patch("coding_agent.microvm_patch.os.replace", side_effect=fail_new):
            with self.assertRaises(WorkspaceError):
                reviewed.apply(self.root)
        self.assertEqual((self.root / "a").read_bytes(), b"first")
        self.assertFalse((self.root / "new").exists())

    def test_patch_rejects_escaped_paths_and_symlink_ancestors(self) -> None:
        with self.assertRaises(WorkspaceError):
            build_patch([], [entry("../outside", b"escape")])
        with self.assertRaises(WorkspaceError):
            build_patch([], [entry("escape", b"../outside", 0o777, "symlink")])
        (self.root / "subdir").symlink_to(self.root.parent)
        with self.assertRaises(PatchConflict):
            build_patch([], [entry("subdir/outside", b"escape")]).apply(self.root)

    def test_sandbox_and_memory_patch_paths_are_disjoint(self) -> None:
        with self.assertRaises(WorkspaceError):
            build_patch([], [entry(".CIPHER/Memory/MEMORY.md", b"guest")])
        with self.assertRaises(WorkspaceError):
            build_patch([], [entry("alias", b".cipher/memory/MEMORY.md", 0o777, "symlink")])
        for name in ("project.py", ".cipher/other.md", ".cipher/memory/../config.md", ".cipher/memory/code.py"):
            with self.subTest(name=name), self.assertRaises(WorkspaceError):
                build_memory_patch({}, {name: FileEntry("file", 0o644, b"memory")})
        with self.assertRaises(WorkspaceError):
            build_memory_patch({}, {".cipher/memory/MEMORY.md": FileEntry("symlink", 0o777, b"other")})
