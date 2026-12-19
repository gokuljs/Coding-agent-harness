from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_agent.tools import WorkspaceToolError, WorkspaceTools


class WorkspaceToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        arena = tempfile.TemporaryDirectory()
        self.addCleanup(arena.cleanup)
        self.root = Path(arena.name) / "workspace"
        self.root.mkdir()
        self.tools = WorkspaceTools(self.root)

    async def test_read_range_and_write_approval_preview(self) -> None:
        path = self.root / "src" / "sample.txt"
        write = await self.tools.prepare("write", {"path": "src/sample.txt", "content": "first\nsecond\n"})
        self.assertFalse(path.parent.exists())
        self.assertIn("+++ b/src/sample.txt", write.approval or "")
        self.assertIn("+second", write.approval or "")
        self.assertIn("Created src/sample.txt", await write.execute())

        read = await self.tools.prepare("read", {"path": "src/sample.txt", "start_line": 2, "line_count": 1})
        self.assertIsNone(read.approval)
        self.assertEqual(await read.execute(), "src/sample.txt (2 lines)\n2: second")

    async def test_edit_keeps_crlf_newlines_and_executable_mode(self) -> None:
        path = self.root / "script.sh"
        path.write_bytes(b"#!/bin/bash\r\nprintf old\r\n")
        path.chmod(0o755)
        edit = await self.tools.prepare("edit", {
            "path": "script.sh", "old_text": "printf old\n", "new_text": "printf new\n",
        })
        self.assertIn("-printf old", edit.approval or "")
        self.assertIn("+printf new", edit.approval or "")
        self.assertEqual(path.read_bytes(), b"#!/bin/bash\r\nprintf old\r\n")
        await edit.execute()
        self.assertEqual(path.read_bytes(), b"#!/bin/bash\r\nprintf new\r\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o755)

    async def test_edit_rejects_ambiguous_overlapping_matches(self) -> None:
        (self.root / "sample.txt").write_text("aaa")
        with self.assertRaisesRegex(WorkspaceToolError, "matches more than once"):
            await self.tools.prepare("edit", {
                "path": "sample.txt", "old_text": "aa", "new_text": "b",
            })

    async def test_stale_preview_leaves_new_content_intact(self) -> None:
        path = self.root / "sample.txt"
        path.write_text("old")
        edit = await self.tools.prepare("edit", {"path": "sample.txt", "old_text": "old", "new_text": "approved"})
        path.write_text("changed")
        with self.assertRaisesRegex(WorkspaceToolError, "changed while awaiting approval"):
            await edit.execute()
        self.assertEqual(path.read_text(), "changed")
        self.assertEqual(list(self.root.iterdir()), [path])

    async def test_file_tools_reject_outside_paths_and_symlink_changes(self) -> None:
        outside = self.root.parent / "outside"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("outside data")
        (self.root / "link").symlink_to(outside, target_is_directory=True)
        (self.root / "secret.txt").symlink_to(secret)
        for path in (str(secret), "../outside/secret.txt", "link/secret.txt", "secret.txt"):
            with self.subTest(path=path), self.assertRaises(WorkspaceToolError):
                read = await self.tools.prepare("read", {"path": path})
                await read.execute()

        write = await self.tools.prepare("write", {"path": "subdir/secret.txt", "content": "new"})
        (self.root / "subdir").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(WorkspaceToolError):
            await write.execute()
        self.assertEqual(secret.read_text(), "outside data")

    async def test_file_tools_reject_the_local_credentials_file(self) -> None:
        path = self.root / ".env"
        path.write_text("OPENAI_API_KEY=example-credential\n")
        editable = await self.tools.prepare("write", {"path": ".env.example", "content": "OPENAI_API_KEY=\n"})
        await editable.execute()

        for name, args in (
            ("read", {"path": ".env"}),
            ("edit", {"path": ".env", "old_text": "example-credential", "new_text": "changed"}),
            ("grep", {"path": ".env", "pattern": "OPENAI"}),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(WorkspaceToolError, "credentials file"):
                await self.tools.prepare(name, args)

        if shutil.which("rg"):
            glob = await self.tools.prepare("glob", {"pattern": ".env"})
            self.assertEqual(await glob.execute(), "No matches.")

    @unittest.skipUnless(shutil.which("rg"), "ripgrep is required")
    async def test_search_results_are_relative_limited_and_skip_symlinks(self) -> None:
        (self.root / "sample.py").write_text("def alpha():\n    return 1\n")
        (self.root / "extra.py").write_text("def beta():\n    return 2\n")
        (self.root / "sample.txt").write_text("plain text\n")
        outside = self.root.parent / "outside.py"
        outside.write_text("def secret():\n    return 'outside'\n")
        (self.root / "escape.py").symlink_to(outside)

        glob = await self.tools.prepare("glob", {"pattern": "*.py"})
        self.assertIsNone(glob.approval)
        self.assertEqual(set((await glob.execute()).splitlines()), {"sample.py", "extra.py"})
        grep = await self.tools.prepare("grep", {"pattern": "^def ", "limit": 1})
        self.assertIsNone(grep.approval)
        match, suffix = (await grep.execute()).splitlines()
        self.assertRegex(match, r"^(sample|extra)\.py:1:def (alpha|beta)\(\):$")
        self.assertEqual(suffix, "[Search output truncated]")
        escaped = await self.tools.prepare("grep", {"pattern": "secret", "path": "escape.py"})
        with self.assertRaises(WorkspaceToolError):
            await escaped.execute()

    @unittest.skipUnless(shutil.which("rg"), "ripgrep is required")
    async def test_grep_treats_a_file_named_dash_as_a_file(self) -> None:
        (self.root / "-").write_text("match\n")
        grep = await self.tools.prepare("grep", {"path": "-", "pattern": "match"})
        self.assertEqual(await grep.execute(), "-:1:match")

    @unittest.skipUnless(shutil.which("rg"), "ripgrep is required")
    async def test_search_uses_host_ripgrep_instead_of_workspace_executable(self) -> None:
        impostor = self.root / "rg"
        impostor.write_text("#!/bin/sh\ntouch ran-workspace-executable\n")
        impostor.chmod(0o755)
        (self.root / "sample.txt").write_text("match\n")
        grep = await self.tools.prepare("grep", {"path": "sample.txt", "pattern": "match"})
        with patch.dict(os.environ, {"PATH": os.pathsep.join((".", os.environ["PATH"]))}):
            self.assertEqual(await grep.execute(), "sample.txt:1:match")
        self.assertFalse((self.root / "ran-workspace-executable").exists())

    @unittest.skipUnless(shutil.which("bash"), "Bash is required")
    async def test_bash_preview_workspace_exit_status_and_credentials(self) -> None:
        nested = self.root / "subdir"
        nested.mkdir()
        args = {"command": "printf '%s' \"${OPENAI_API_KEY:-missing}\" > note; printf result; exit 3", "cwd": "subdir"}
        with patch.dict(os.environ, {"OPENAI_API_KEY": "example-credential"}):
            bash = await self.tools.prepare("bash", args)
            self.assertIn(str(nested.resolve()), bash.approval or "")
            self.assertIn(args["command"], bash.approval or "")
            self.assertFalse((nested / "note").exists())
            self.assertEqual(await bash.execute(), "Exit code 3\nresult")
        self.assertEqual((nested / "note").read_text(), "missing")

    @unittest.skipUnless(shutil.which("bash"), "Bash is required")
    async def test_bash_rejects_a_replaced_working_directory_after_preview(self) -> None:
        nested = self.root / "subdir"
        nested.mkdir()
        bash = await self.tools.prepare("bash", {"command": "touch ran-command", "cwd": "subdir"})
        nested.rename(self.root / "old-subdir")
        nested.mkdir()
        with self.assertRaisesRegex(WorkspaceToolError, "directory changed"):
            await bash.execute()
        self.assertFalse((nested / "ran-command").exists())

    @unittest.skipUnless(shutil.which("bash"), "Bash is required")
    async def test_long_bash_output_preserves_the_final_failure(self) -> None:
        command = "printf start; printf '%040000d' 0; printf 'AssertionError: wrong status'; exit 3"
        result = await (await self.tools.prepare("bash", {"command": command})).execute()
        self.assertTrue(result.startswith("Exit code 3\nstart"))
        self.assertIn("AssertionError: wrong status", result[-180:])
        self.assertLess(len(result), 33000)

    @unittest.skipUnless(shutil.which("bash"), "Bash is required")
    async def test_truncated_log_can_be_inspected_only_in_its_session(self) -> None:
        cmd = "printf '%030000dAssertionError: middle%030000d' 0 0; exit 1"
        result = await (await self.tools.prepare("bash", {"command": cmd})).execute()
        self.assertNotIn("middle", result)
        self.assertIn("log_id=", result[-160:])
        args = {"log_id": result.split("log_id=")[-1].split()[0], "offset": 28000}
        read = await self.tools.prepare("command_output", args)
        self.assertIn("AssertionError: middle", await read.execute())
        other = await WorkspaceTools(self.root).prepare("command_output", args)
        with self.assertRaises(WorkspaceToolError):
            await other.execute()
        self.tools.clear_logs()
        with self.assertRaises(WorkspaceToolError):
            await read.execute()

    @unittest.skipUnless(shutil.which("bash"), "Bash is required")
    async def test_bash_exposes_bounded_streams_and_status(self) -> None:
        cmd = "printf '%090000dout' 0; printf '%090000derr' 0 >&2; exit 7"
        result = await (await self.tools.prepare("bash", {"command": cmd})).execute()
        self.assertEqual(result.exit_code, 7)
        self.assertFalse(result.timed_out)
        self.assertTrue(result.truncated)
        self.assertGreaterEqual(result.duration_ms, 0)
        for stream, suffix in [(result.stdout, "out"), (result.stderr, "err")]:
            self.assertLessEqual(len(stream), 32768)
            self.assertTrue(stream.endswith(suffix))

    @unittest.skipUnless(shutil.which("bash"), "Bash is required")
    async def test_bash_output_limit_and_timeout(self) -> None:
        large = await self.tools.prepare("bash", {"command": "printf '%040000d' 0"})
        output = await large.execute()
        self.assertIn("[Output truncated]", output)
        self.assertLess(len(output), 33000)
        timed = await self.tools.prepare("bash", {"command": "sleep 5", "timeout_seconds": 1})
        result = await timed.execute()
        self.assertEqual(result, "Timed out after 1s")
        self.assertTrue(result.timed_out)
        self.assertNotEqual(result.exit_code, 0)

    async def test_invalid_arguments_do_not_echo_raw_input(self) -> None:
        for name, args in (("unknown", {}), ("read", {"path": "sample", "line_count": "invalid"})):
            with self.subTest(name=name), self.assertRaises(WorkspaceToolError) as failure:
                await self.tools.prepare(name, args)
            self.assertNotIn("'invalid'", str(failure.exception))
