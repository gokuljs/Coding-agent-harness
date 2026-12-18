import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from coding_agent.socraticode import configure
from coding_agent.tools import WorkspaceTools


# A real stdio subprocess running a disposable MCP fixture. No service or network required.
SERVER = """
import json, os, sys
from pathlib import Path
base = Path(__file__).parent
with (base / 'calls').open('w') as calls:
    print(json.dumps(dict(os.environ)), file=calls, flush=True)
    for line in sys.stdin:
        msg = json.loads(line)
        print(line.strip(), file=calls, flush=True)
        if msg["method"] == "initialize":
            result = {"protocolVersion":"2025-06-18","serverInfo":{"name":"socraticode","version":"1.16.2"},
                      "capabilities":{"tools":{}}}
        elif msg["method"] == "notifications/initialized":
            continue
        else:
            print(json.dumps({"jsonrpc":"2.0", "method":"notifications/message","params":{}}))
            text = (base / msg["params"]["name"]).read_text()
            result = {"content":[{"type":"text","text":text}]}
        print(json.dumps({"jsonrpc":"2.0","id":msg["id"],"result":result}), flush=True)
"""


class SocratiCodeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "failed-tests"
        self.root.mkdir()
        self.tools = WorkspaceTools(self.root)
        self.dist = base / "dist"
        self.dist.mkdir()
        self.server = self.dist / "index.js"
        self.server.write_text(SERVER)
        self.manifest = base / "package.json"
        self.manifest.write_text(json.dumps({"name": "socraticode", "version": "1.16.2"}))
        self.calls = self.dist / "calls"
        self.settings = {
            "CIPHER_SOCRATICODE_ROOT": str(self.root),
            "CIPHER_SOCRATICODE_NODE": sys.executable,
            "CIPHER_SOCRATICODE_SERVER": str(self.server),
            "CIPHER_SOCRATICODE_MODEL": "local-model",
            "CIPHER_SOCRATICODE_DIMENSIONS": "768",
        }
        self.collection = "codebase_" + hashlib.sha256(str(self.root).encode()).hexdigest()[:12]
        self.profile = {
            "schemaVersion": 1, "kind": "code", "indexFormatVersion": 2, "source": "fresh",
            "legacyUnverifiedFields": [],
            "embedding": {"provider": "lmstudio", "model": "local-model", "dimensions": 768},
        }
        self.payload = {
            "collectionName": self.collection, "projectPath": str(self.root), "indexingStatus": "completed",
            "effectiveIndexProfile": json.dumps(self.profile), "fileHashes": '{"main.py":"1234567890123456"}',
        }
        self.get = self.enterContext(patch("coding_agent.socraticode.snapshot._get"))
        self.get.return_value = {"result": {"payload": self.payload}}
        self.status = (
            f"Project: {self.root}\nCollection: {self.collection}\nStatus: green\nIndexed chunks: 3\n"
            "File watcher: disabled (SOCRATICODE_WATCHER=off)\nCode graph: not built"
        )
        (self.dist / "codebase_status").write_text(self.status)

    async def test_opt_in_is_local_to_one_project_and_preparation_cannot_launch(self):
        self.assertIs(configure(self.tools, {}), self.tools)
        wrong = {**self.settings, "CIPHER_SOCRATICODE_ROOT": str(self.root.parent)}
        self.assertIs(configure(self.tools, wrong), self.tools)
        remote = object()
        self.assertIs(configure(remote, self.settings), remote)
        connector = configure(self.tools, self.settings)
        self.assertIn("codebase_status", [d.name for d in connector.definitions])
        with self.assertRaises(ValueError):
            await connector.prepare("codebase_status", {"projectPath": str(self.root.parent)})
        prepared = await connector.prepare("codebase_status", {})
        self.assertIn(str(self.server), prepared.approval)
        self.assertIn(str(self.root), prepared.approval)
        self.assertFalse(self.calls.exists())
        self.get.assert_not_called()
        (self.root / "note").write_text("hello")
        read = await connector.prepare("read", {"path": "note"})
        self.assertIn("hello", await read.execute())

    async def run_status(self):
        tool = await configure(self.tools, self.settings).prepare("codebase_status", {})
        return await tool.execute()

    async def test_approved_status_runs_a_scoped_snapshot_process(self):
        with patch.dict(os.environ, {"API_KEY": "example", "SOCRATICODE_AUTO_RESUME": "all"}):
            self.assertIn("3 chunks", await self.run_status())
        environment, *requests = map(json.loads, self.calls.read_text().splitlines())
        point = UUID(hashlib.sha256(self.collection.encode()).hexdigest()[:32])
        self.get.assert_called_once_with(f"/collections/socraticode_metadata/points/{point}")
        self.assertEqual(environment["SOCRATICODE_PROJECT_ID"], self.collection.removeprefix("codebase_"))
        self.assertNotIn("API_KEY", environment)
        self.assertEqual(environment["SOCRATICODE_AUTO_RESUME"], "off")
        self.assertEqual(environment["SOCRATICODE_WATCHER"], "off")
        self.assertEqual(environment["QDRANT_MODE"], "external")
        self.assertEqual(environment["EMBEDDING_PROVIDER"], "lmstudio")
        self.assertEqual(environment["LMSTUDIO_URL"], "http://127.0.0.1:1234/v1")
        self.assertEqual([msg["method"] for msg in requests],
                         ["initialize", "notifications/initialized", "tools/call"])
        self.assertEqual(requests[-1]["params"], {
            "name": "codebase_status", "arguments": {"projectPath": str(self.root)},
        })

    async def test_unavailable_server_and_missing_metadata_never_launch_a_process(self):
        self.get.side_effect = ConnectionRefusedError
        self.assertIn("grep", await self.run_status())
        self.get.side_effect = None
        self.get.return_value = {"result": None}
        self.assertIn("grep", await self.run_status())
        self.server.unlink()
        self.assertIn("grep", await self.run_status())
        self.assertFalse(self.calls.exists())

    async def test_rejects_unsupported_versions_shared_projects_and_profile_mismatches_before_launch(self):
        for config in ({"projectId": "shared"}, {"linkedProjects": ["../other"]}):
            (self.root / ".socraticode.json").write_text(json.dumps(config))
            self.assertIn("grep", await self.run_status())
        (self.root / ".socraticode.json").unlink()
        self.get.assert_not_called()
        for update in (
            {"collectionName": "other"}, {"projectPath": str(self.root.parent)},
            {"indexingStatus": "in-progress"}, {"effectiveIndexProfile": "{}"},
            {"effectiveIndexProfile": json.dumps({**self.profile, "legacyUnverifiedFields": ["model"]})},
            {"effectiveIndexProfile": json.dumps({**self.profile, "embedding": {"provider": "openai"}})},
        ):
            with self.subTest(update=update), patch.dict(self.payload, update):
                self.assertIn("grep", await self.run_status())
        self.manifest.write_text('{"name":"socraticode","version":"1.12.0"}')
        self.assertIn("grep", await self.run_status())
        self.assertFalse(self.calls.exists())

    async def test_missing_or_malformed_response_and_timeout_keep_builtins(self):
        for response in ("No index found", self.status + "\nIndex profile: legacy", "sensitive data"):
            (self.dist / "codebase_status").write_text(response)
            result = await self.run_status()
            self.assertIn("grep", result)
            self.assertNotIn("sensitive data", result)
        self.server.write_text("import time; time.sleep(10)")
        with patch("coding_agent.socraticode.TIMEOUT", 0.1):
            self.assertIn("grep", await self.run_status())

    def snapshot(self, name, content):
        self.payload["fileHashes"] = json.dumps({
            name: hashlib.sha256(content.encode()).hexdigest()[:16],
        })
        (self.dist / "codebase_search").write_text(
            'Search results for "entry" (1 matches):\n\n'
            "ℹ INDEX SNAPSHOT: File watching is disabled by SOCRATICODE_WATCHER=off.\n"
            "  Results reflect the last explicit codebase_index or codebase_update.\n"
            f"--- {name} (lines 2-2) [python] score: 0.7880 ---\nNever trust this snippet\n"
        )

    async def search(self):
        connector = configure(self.tools, self.settings)
        tool = await connector.prepare("codebase_search", {"query": "entry"})
        self.assertIn("entry", tool.approval)
        self.assertIn("LM Studio", tool.approval)
        self.assertIn("127.0.0.1:1234", tool.approval)
        self.assertIn("raw query and embedding vector to Qdrant", tool.approval)
        return await tool.execute()

    async def test_search_only_returns_verified_local_content_after_status(self):
        content = "first\nsecond\n"
        self.snapshot("main.py", content)
        (self.root / "main.py").write_text(content)
        result = await self.search()
        self.assertIn("main.py", result)
        self.assertIn("second", result)
        self.assertNotIn("Never trust", result)
        requests = list(map(json.loads, self.calls.read_text().splitlines()[3:]))
        self.assertEqual([msg["params"]["name"] for msg in requests], ["codebase_status", "codebase_search"])
        self.assertEqual(requests[-1]["params"]["arguments"], {
            "query": "entry", "projectPath": str(self.root), "includeLinked": False, "limit": 5,
        })

    async def test_does_not_send_query_when_status_fails_or_profile_changes(self):
        (self.dist / "codebase_status").write_text(self.status + "\nWarning: another MCP process")
        self.assertIn("grep", await self.search())
        self.assertNotIn("codebase_search", self.calls.read_text())
        (self.dist / "codebase_status").write_text(self.status)
        self.get.side_effect = [self.get.return_value, {"result": {"payload": {}}}]
        self.assertIn("grep", await self.search())
        self.assertNotIn("codebase_search", self.calls.read_text())

    async def test_no_arbitrary_endpoints_paths_or_linked_projects(self):
        connector = configure(self.tools, self.settings)
        for arg in ({"query": "entry", "includeLinked": True}, {"projectPath": ".."}, {"query": "x\nentry"}):
            with self.assertRaises(ValueError):
                await connector.prepare("codebase_search", arg)
        self.assertFalse(self.calls.exists())
        content = "first\nprivate\n"
        (self.root / "note").write_text(content)
        (self.root / "linked").symlink_to(self.root / "note")
        (self.root / ".env").write_text(content)
        for path in ("../other", "/etc/passwd", "linked", ".env"):
            with self.subTest(path=path):
                self.snapshot(path, content)
                self.assertIn("grep", await self.search())
        self.snapshot("note", "old text")
        self.assertIn("grep", await self.search())

    async def test_search_bounds_large_results_and_handles_malformed_hits(self):
        content = "line\n" + ("value" * 10000)
        self.snapshot("main.py", content)
        (self.root / "main.py").write_text(content)
        result = await self.search()
        self.assertIn("value", result)
        self.assertLess(len(result.encode()), 33000)
        (self.dist / "codebase_search").write_text("untrusted text")
        self.assertIn("grep", await self.search())
