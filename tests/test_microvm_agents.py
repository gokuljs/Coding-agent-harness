"""Exercise the real host/runner protocol in one local process, without AWS."""

import asyncio
import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from coding_agent.microvm import MicroVMTools, RemoteError, RemoteHTTPError
from coding_agent.microvm_runner import Runner, RunnerHandler


class GuestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        top = Path(folder).resolve()
        self.host = top / "checkout"
        self.host.mkdir()
        (self.host / "code").write_text("original")
        self.runner = Runner(top / "guest", None)
        self.addCleanup(self.runner.close)
        self.aws = Mock()
        self.aws.run_microvm.return_value = {"microvmId": "one", "endpoint": "one.on.aws"}
        self.aws.create_microvm_auth_token.return_value = {"authToken": {"X-aws-proxy-auth": "test"}}

        def request(endpoint, aws_token, control_token, path, body):
            # Run the HTTP handler with in-memory streams, no sockets or external traffic.
            method = "GET" if body is None else "POST"
            payload = json.dumps(body).encode()
            headers = (f"{method} {path} HTTP/1.0\r\nAuthorization: Bearer {control_token}\r\n"
                       f"Content-Length: {len(payload)}\r\n\r\n")
            response = io.BytesIO()
            stream = SimpleNamespace(makefile=lambda *_: io.BytesIO(headers.encode() + payload),
                                     settimeout=lambda _: None, sendall=response.write)
            RunnerHandler(stream, ("127.0.0.1", 0), SimpleNamespace(runner=self.runner))
            head, data = response.getvalue().split(b"\r\n\r\n", 1)
            status = int(head.split()[1])
            if status != 200:
                raise RemoteHTTPError(status, json.loads(data)["error"])
            return json.loads(data)

        self.main = MicroVMTools(self.host, "region", "arn:aws:lambda:region:image", "1", aws=self.aws, request=request)
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=self.enterContext(tempfile.TemporaryDirectory())))
        self.main.request_upload = AsyncMock(return_value="approved")
        self.addAsyncCleanup(self.main.close)


class GuestWorkspaces(GuestCase):
    async def fork(self, parent=None, *, readonly=False):
        child = await (parent or self.main).fork_workspace(readonly=readonly)
        self.addAsyncCleanup(child.discard_workspace)
        return child

    async def write(self, tools, path, content):
        action = await tools.prepare("write", {"path": path, "content": content})
        await action.execute()

    async def files(self, tools):
        return {f["path"]: base64.b64decode(f["data"]).decode() for f in await tools.snapshot_files()}

    async def test_one_guest_nested_forks_publish_only_to_immediate_parent(self):
        await self.write(self.main, "code", "pending")
        writer = await self.fork()
        self.assertEqual((await self.files(writer))["code"], "pending")
        await self.write(writer, "code", "writer")
        nested = await self.fork(writer)
        self.assertEqual((await self.files(nested))["code"], "writer")
        await self.write(nested, "tests/login", "test")
        with self.assertRaises(RemoteError):
            await self.main.merge_workspace(nested)
        with self.assertRaises(RemoteError):
            await nested.review_patch()
        self.assertEqual(await writer.merge_workspace(nested), ["tests/login"])
        await nested.discard_workspace()
        self.assertEqual(await self.files(self.main), {"code": "pending"})
        self.assertEqual(await self.main.merge_workspace(writer), ["code", "tests/login"])
        await writer.close()
        self.aws.run_microvm.assert_called_once()
        self.aws.terminate_microvm.assert_not_called()
        self.assertEqual((self.host / "code").read_text(), "original")
        self.assertFalse((self.host / "tests").exists())
        review = await self.main.review_patch()
        await review.apply()
        self.assertEqual((self.host / "code").read_text(), "writer")
        self.assertEqual((self.host / "tests/login").read_text(), "test")
        self.assertIsNone(await self.main.review_patch())

    async def test_concurrent_writers_merge_disjoint_lines_and_reject_overlap_before_any_write(self):
        await self.write(self.main, "code", "one\ntwo\nthree\n")
        left, right, other = await asyncio.gather(self.fork(), self.fork(), self.fork())
        await asyncio.gather(
            self.write(left, "code", "1\ntwo\nthree\n"),
            self.write(right, "code", "one\ntwo\n3\n"),
            self.write(other, "code", "conflict\ntwo\nthree\n"),
        )
        await self.write(other, "a", "must stay private")
        self.assertEqual(await self.main.merge_workspace(left), ["code"])
        self.assertEqual(await self.main.merge_workspace(right), ["code"])
        with self.assertRaises(RemoteError):
            await self.main.merge_workspace(other)
        self.assertEqual(await self.files(self.main), {"code": "1\ntwo\n3\n"})

    async def test_discard_cancels_only_its_own_call_and_blocks_late_merge(self):
        left, right = await asyncio.gather(self.fork(), self.fork())
        for tools in (left, right):
            await tools._send("/prepare", {"call_id": "job", "name": "bash", "arguments": {"command": "sleep 30"}})
            await tools._send("/execute", {"call_id": "job"})
        await left.discard_workspace()
        self.assertEqual((await right._send("/calls/job"))["state"], "running")
        with self.assertRaises(RemoteError):
            await self.main.merge_workspace(left)
        with self.assertRaises(RemoteError):
            await left.snapshot_files()
        await right.discard_workspace()
        self.assertEqual(await self.files(self.main), {"code": "original"})

    async def test_reader_denied_writes_and_processes_even_through_raw_requests(self):
        reader = await self.fork(readonly=True)
        action = await reader.prepare("read", {"path": "code"})
        self.assertIn("original", await action.execute())
        for name, args in (("write", {"path": "x", "content": "x"}), ("bash", {"command": "true"})):
            with self.assertRaises(RemoteError):
                await reader._send("/prepare", {"call_id": name, "name": name, "arguments": args})
        with self.assertRaises(RemoteError):
            await reader._send("/process", {"id": "check", "action": "start", "argv": ["true"], "cwd": "."})
        with self.assertRaises(RemoteError):
            await reader.fork_workspace()
        self.assertEqual(await self.files(reader), {"code": "original"})

    async def test_role_catalog_cannot_enter_an_upload_or_be_published(self):
        roles = self.host / ".cipher" / "roles"
        roles.mkdir(parents=True)
        (roles / "agent.toml").write_text("sensitive")
        child = await self.fork()
        self.assertEqual(await self.files(child), {"code": "original"})
        with self.assertRaises(RemoteError):
            await self.write(child, ".cipher/roles/new.toml", "blocked")
        self.assertIsNone(await self.main.review_patch())

    async def test_discard_parent_stops_nested_processes_and_removes_private_directories(self):
        writer = await self.fork()
        nested = await self.fork(writer)
        await nested._send("/process", {"id": "check", "action": "start", "argv": ["sleep", "60"], "cwd": "."})
        await writer.discard_workspace()
        with self.assertRaises(RemoteError):
            await nested.snapshot_files()
        self.assertEqual(list(self.runner.root.parent.glob("cipher-agent-*")), [])
        self.assertEqual(await self.files(self.main), {"code": "original"})

    async def test_guest_mutation_invalidates_local_review(self):
        await self.write(self.main, "code", "first version")
        patch = await self.main.review_patch()
        await self.write(self.main, "code", "second version")
        with self.assertRaises(RemoteError):
            await patch.apply()
        self.assertEqual((self.host / "code").read_text(), "original")

    async def test_prerequisites_are_private_transitive_and_do_not_count_as_new_edits(self):
        first, second, reader = await asyncio.gather(self.fork(), self.fork(), self.fork(readonly=True))
        await self.write(first, "code", "initial fix")
        self.assertEqual(await second.import_workspace(first), ["code"])
        await self.write(second, "check", "test")
        self.assertEqual(await reader.import_workspace(second), ["check", "code"])
        self.assertEqual(await self.files(reader), {"check": "test", "code": "initial fix"})
        self.assertEqual(await self.files(self.main), {"code": "original"})
        with self.assertRaises(RemoteError):
            await second.import_workspace(reader)
        with self.assertRaises(RemoteError):
            await self.main.import_workspace(first)
        self.assertEqual(await self.main.merge_workspace(first), ["code"])
        self.assertEqual(await self.main.merge_workspace(second), ["check"])
        self.assertEqual(await self.main.merge_workspace(reader), [])


class FileMerges(unittest.TestCase):
    def merge(self, base, ours, theirs):
        from coding_agent.microvm_patch import merge_entries
        from coding_agent.microvm_workspace import FileEntry

        def files(items):
            return {name: FileEntry("file", 0o644, content) for name, content in items.items()}

        return {name: item.data for name, item in merge_entries(files(base), files(ours), files(theirs)).items()}

    def test_combine_disjoint_edits_and_each_identical_edit_once(self):
        result = self.merge(
            {"code": b"a\nb\nc\n", "gone": b"old"},
            {"code": b"new\na\nB\nc\n", "shared": b"x"},
            {"code": b"new\na\nb\nC\n", "shared": b"x", "gone": b"old"},
        )
        self.assertEqual(result, {"code": b"new\na\nB\nC\n", "shared": b"x"})

    def test_incompatible_file_and_directory_changes_fail_closed(self):
        from coding_agent.microvm_patch import PatchConflict

        for base, ours, theirs in [
            ({"code": b"x"}, {"code": b"y"}, {}),
            ({"code": b"a\n"}, {"code": b"x\na\n"}, {"code": b"y\na\n"}),
            ({"code": b"\0\na\nb"}, {"code": b"\0\nx\nb"}, {"code": b"\0\na\ny"}),
            ({}, {"dir": b"file"}, {"dir/item": b"other"}),
        ]:
            with self.subTest(ours=ours), self.assertRaises(PatchConflict):
                self.merge(base, ours, theirs)
