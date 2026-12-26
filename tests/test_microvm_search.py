"""File discovery on legacy and file-only MicroVMs uses guest data exclusively."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from coding_agent.microvm import MicroVMTools, RemoteError, RemoteTool
from coding_agent.microvm_workspace import FileEntry
from coding_agent.tools import WorkspaceToolError


def file(path, data=b""):
    return FileEntry("file", 0o644, data).wire(path)


class SnapshotSearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "host.py").write_text("not in guest")
        self.tools = MicroVMTools(root, "region", "image", "version")
        self.files = [
            file("main.py", b"test = 1\n"),
            file("src/app.py", b"# Example\ntest = 2\n"),
            file("src/lib/core.py", b"test = 3\n"),
            file("src/readme.md"),
            file("src2/lib/core.py"),
            FileEntry("symlink", 0o777, b"main.py").wire("link.py"),
            file(".cipher/memory/hidden.py"),
        ]
        self.tools.ensure_started = AsyncMock()
        self.tools._send = AsyncMock(return_value={"files": self.files})

    async def search(self, pattern, name="glob", **kwargs):
        prepared = await self.tools.prepare(name, dict(pattern=pattern, **kwargs))
        self.assertIsNone(prepared.approval)
        self.assertFalse(prepared.auto_eligible)
        return await prepared.execute()

    async def test_recursive_globs_use_the_current_guest_snapshot_without_processes(self):
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected host process")):
            prepared = await self.tools.prepare_call("glob", {"pattern": "**/*.py"}, "first")
            self.files.append(file("new.py"))
            self.assertEqual((await prepared.execute()).splitlines(),
                             ["main.py", "src/app.py", "src/lib/core.py", "src2/lib/core.py", "new.py"])
        self.tools._send.assert_awaited_once_with("/workspace")
        self.assertFalse(self.tools.automatic_ready)

    async def test_globs_respect_scopes_components_and_result_limits(self):
        for pattern in ("*", "**"):
            self.assertEqual(await self.search(pattern, path="./src/"), "src/app.py\nsrc/lib/core.py\nsrc/readme.md")
        self.assertEqual(await self.search("src/*.py"), "src/app.py")
        self.assertEqual(await self.search("src/**/[ac]*.py"), "src/app.py\nsrc/lib/core.py")
        self.assertEqual(await self.search("*.py", path="src", limit=1), "src/app.py\n[Search output truncated]")
        self.assertEqual(await self.search("*.txt"), "No matches.")

    async def test_invalid_or_excluded_paths_cannot_expose_host_files(self):
        for path in ("/tmp", "../src", "src/../src2", ".aws", ".env", "dir\\file", "bad\0path"):
            with self.subTest(path=path), self.assertRaises(WorkspaceToolError):
                await self.search("*", path=path)
        for args in ({"limit": 0}, {"limit": 201}, {"unexpected": True}):
            with self.assertRaises(WorkspaceToolError):
                await self.search("*", **args)
        for pattern in ("../*.py", "/tmp/*", "bad\0glob"):
            with self.assertRaises(WorkspaceToolError):
                await self.search(pattern)
        self.tools._send.assert_not_awaited()
        for path in ("link.py", "main.py"):
            with self.assertRaises(WorkspaceToolError):
                await self.search("*", path=path)
        self.files.append(file("credentials.json"))
        with self.assertRaises(RemoteError):
            await self.search("*")

    async def test_grep_uses_text_files_only_and_never_falls_back_to_a_shell(self):
        self.files.append(file("src/bin", b"test = 4\x00"))
        self.assertEqual(await self.search(r"^test = \d", "grep", path="src"),
                         "src/app.py:2:test = 2\nsrc/lib/core.py:1:test = 3")
        self.assertEqual(await self.search("test", "grep", path="main.py"), "main.py:1:test = 1")
        with self.assertRaises(WorkspaceToolError):
            await self.search("(?=unsupported)", "grep")
        with self.assertRaises(RemoteError):
            await self.tools.prepare("bash", {"command": "pwd"})
        self.assertTrue(all(c.args == ("/workspace",) for c in self.tools._send.await_args_list))

    async def test_search_skips_oversize_files_and_stops_at_the_output_budget(self):
        self.files[:] = [file("large.txt", b"x" * (2 * 1024 * 1024 + 1))]
        self.assertEqual(await self.search("x", "grep"), "No matches.")
        self.files[:] = [file("text.txt", (b"x" * 500 + b"\n") * 180)]
        output = await self.search("^x", "grep", limit=200)
        self.assertTrue(output.endswith("[Output truncated]"))
        self.assertLess(len(output), 33 * 1024)

    async def test_verified_images_still_use_their_own_search(self):
        self.tools._isolated = True
        self.tools._send.return_value = {"approval": None}
        for name in ("glob", "grep"):
            call = await self.tools.prepare(name, {"pattern": "search"})
            self.assertIsInstance(call, RemoteTool)
            self.assertEqual(self.tools._send.await_args.args[0], "/prepare")
