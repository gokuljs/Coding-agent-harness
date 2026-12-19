import sys
import tempfile
import unittest
from pathlib import Path

from coding_agent.feedback.execution.processes import ProcessManager


# The fake server runs over real, framed stdio. It rejects a second open of
# the same file and publishes a stale diagnostic before the current one.
SERVER = r"""
import json, sys
with open("launches", "a") as stream:
    stream.write("start\n")
source = sys.stdin.buffer
opened = set()

def send(**payload):
    data = json.dumps({"jsonrpc": "2.0", **payload}).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
    sys.stdout.buffer.flush()

while header := source.readline():
    length = int(header.split(b":")[1])
    assert source.readline() == b"\r\n"
    request = json.loads(source.read(length))
    method = request.get("method")
    params = request.get("params")
    if method == "initialize":
        send(id=1, method="workspace/configuration", params={"items": [{}]})
        send(id=request["id"], result={"capabilities": {}})
    elif "result" in request:
        assert request["result"] == [None]
    elif method in ("textDocument/didOpen", "textDocument/didChange"):
        doc = params["textDocument"]
        uri, version = doc["uri"], doc["version"]
        if method.endswith("didOpen"):
            assert uri not in opened
            opened.add(uri)
            text = doc["text"]
        else:
            assert uri in opened
            text = params["contentChanges"][0]["text"]
        error = {"message": "Wrong type", "code": 42, "range": {"start": {"line": 1, "character": 2}}}
        for v in (version - 1, version):
            send(method="textDocument/publishDiagnostics", params={
                "uri": uri, "version": v, "diagnostics": [error] if v != version or "bad" in text else []})
"""


class LanguageServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from coding_agent.feedback.providers.lsp import LanguageServers

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.manager = ProcessManager(self.root)
        self.addAsyncCleanup(self.manager.close)
        self.servers = LanguageServers(self.manager, timeout=2)
        self.addAsyncCleanup(self.servers.close)

    async def test_reuses_one_process_and_ignores_delayed_versions(self):
        argv = (sys.executable, "-u", "-c", SERVER)
        log = self.root / "launches"
        self.assertFalse(log.exists())
        for text, count in (("bad ☃", 1), ("corrected", 0), ("bad", 1)):
            result = await self.servers.diagnostics(argv, self.root, self.root / "file.py", "python", text)
            self.assertEqual(len(result), count)
        self.assertEqual(log.read_text(), "start\n")
        await self.servers.close()

    async def test_missing_server_is_not_a_clean_result(self):
        with self.assertRaises(FileNotFoundError):
            await self.servers.diagnostics(("missing",), self.root, self.root / "a", "test", "")
