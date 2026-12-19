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
    elif method in ("textDocument/definition", "textDocument/references", "textDocument/hover", "textDocument/signatureHelp"):
        query_uri = params["textDocument"]["uri"]
        assert query_uri in opened
        assert params["position"] == {"line": 0, "character": 1}
        if method.endswith("references"):
            assert params["context"]["includeDeclaration"]
        send(id=request["id"], result={"method": method})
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
            result = await self.servers.diagnostics(argv, self.root, self.root / "file.py", "python", text, grant="test")
            self.assertEqual(len(result), count)
        self.assertEqual(log.read_text(), "start\n")
        await self.servers.close()

    async def test_missing_server_is_not_a_clean_result(self):
        with self.assertRaises(FileNotFoundError):
            await self.servers.diagnostics(("missing",), self.root, self.root / "a", "test", "", grant="test")


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from coding_agent.feedback.providers import ProviderSet

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.manager = ProcessManager(self.root)
        self.addAsyncCleanup(self.manager.close)
        self.approvals = []
        self.providers = ProviderSet(self.root, self.manager, self.approve, self.execute)
        self.addAsyncCleanup(self.providers.close)
        self.allowed = True
        self.use_fallback = False

    async def approve(self, argv, cwd, definitions):
        self.approvals.append((argv, cwd, definitions))
        if self.use_fallback and argv[0] == "pyright-langserver":
            raise FileNotFoundError
        return "test" if self.allowed else None

    async def execute(self, argv, cwd):
        from types import SimpleNamespace

        self.assertEqual(argv, ("pyright", "--outputjson", "example.py"))
        return SimpleNamespace(exit_code=1, stdout="wrong type", stderr="", truncated=False, timed_out=False)

    def install(self, binary):
        import os
        from unittest.mock import patch

        fake = self.root / binary
        fake.write_text(f"#!{sys.executable}\n" + SERVER)
        fake.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {"PATH": str(self.root)}))

    async def check(self, relative, text):
        (self.root / relative).write_text(text)
        check, = self.providers.checks("file_changed", frozenset([relative]))
        return await self.providers.run(check)

    async def test_pyright_verifies_a_fix_and_preserves_locations(self):
        (self.root / "pyproject.toml").touch()
        self.install("pyright-langserver")
        bad = await self.check("example.py", '# example\nn: int = "bad"')
        self.assertEqual(self.approvals[0][:2], (("pyright-langserver", "--stdio"), self.root))
        self.assertEqual(bad.status, "failed")
        finding, = bad.findings
        self.assertEqual((finding.path, finding.line, finding.column, finding.code), ("example.py", 2, 3, "42"))
        fixed = await self.check("example.py", "# example\nn: int = 1")
        self.assertEqual(fixed.status, "passed")
        self.assertEqual(fixed.findings, ())

    async def test_missing_server_requests_separate_permission_for_fallback(self):
        (self.root / "pyproject.toml").touch()
        self.use_fallback = True
        result = await self.check("example.py", "bad")
        self.assertEqual(result.status, "failed")
        self.assertEqual([a[0][0] for a in self.approvals], ["pyright-langserver", "pyright"])

    async def test_denied_diagnostic_does_not_start_a_fallback(self):
        (self.root / "pyproject.toml").touch()
        self.install("pyright-langserver")
        self.allowed = False
        self.assertEqual((await self.check("example.py", "bad")).status, "denied")
        self.assertFalse((self.root / "launches").exists())
        self.assertEqual(len(self.approvals), 1)

    async def test_web_package_shares_one_server_for_typescript_and_javascript(self):
        (self.root / "tsconfig.json").write_text("{}")
        (self.root / "package.json").write_text("{}")
        self.install("typescript-language-server")
        for extension in ("tsx", "jsx", "ts", "js"):
            name = f"example.{extension}"
            broken = await self.check(name, 'import "./bad";')
            self.assertEqual(broken.status, "failed")
            repaired = await self.check(name, "export const answer = 42")
            self.assertEqual(repaired.status, "passed")
        self.assertEqual(self.approvals[0][0], ("typescript-language-server", "--stdio"))
        self.assertEqual((self.root / "launches").read_text(), "start\n")

    async def test_go_diagnostics_stay_in_innermost_module(self):
        (self.root / "go.mod").write_text("module example.com/outer")
        module = self.root / "inner"
        module.mkdir()
        (module / "go.mod").write_text("module example.com/inner")
        self.install("gopls")
        error = await self.check("inner/main.go", 'package test\nvar value int = "bad"')
        self.assertEqual(self.approvals[0][:2], (("gopls",), module))
        self.assertEqual(error.status, "failed")
        self.assertEqual(error.findings[0].path, "inner/main.go")
        self.assertEqual((await self.check("inner/main.go", "package test\nvar value int = 1")).status, "passed")

    async def test_rust_repair_ignores_diagnostics_for_previous_version(self):
        (self.root / "Cargo.toml").write_text('[package]\nname="test"\nversion="1.0.0"\n')
        (self.root / "src").mkdir()
        self.install("rust-analyzer")
        result = await self.check("src/lib.rs", 'fn number() -> i32 { "bad" }')
        self.assertEqual(result.status, "failed")
        self.assertEqual(self.approvals[0][0], ("rust-analyzer",))
        result = await self.check("src/lib.rs", "fn number() -> i32 { 1 }")
        self.assertEqual(result.status, "passed")

    async def test_symbol_queries_share_an_approved_server(self):
        (self.root / "pyproject.toml").touch()
        (self.root / "file.py").write_text("x = 1")
        self.install("pyright-langserver")
        for operation, name in (("references", "references"), ("definition", "definition"),
                                ("hover", "hover"), ("signature", "signatureHelp")):
            result = await self.providers.query(operation, "file.py", 1, 2)
            self.assertIn("textDocument/" + name, result)
        self.assertEqual((self.root / "launches").read_text(), "start\n")

    async def test_rejects_query_for_escaping_path_before_startup(self):
        (self.root / "pyproject.toml").touch()
        (self.root / "link.py").symlink_to(__file__)
        for path in ("../file.py", "link.py", "/tmp/file.py"):
            with self.assertRaises((ValueError, FileNotFoundError)):
                await self.providers.query("definition", path, 1, 1)
        self.assertEqual(self.approvals, [])

    async def test_restarts_running_server_when_approved_script_changes(self):
        from coding_agent.feedback.engine import FeedbackEngine
        from coding_agent.feedback.session import VerificationSession

        async def approve(resolve):
            self.approvals.append((await resolve()).fingerprint)
            return True

        (self.root / "pyproject.toml").touch()
        (self.root / ".cipher").mkdir()
        (self.root / ".cipher/feedback.toml").write_text(
            f'[lsp]\ncommand = ["{sys.executable}", "server.py"]\n'
        )
        script = self.root / "server.py"
        script.write_text(SERVER)
        session = VerificationSession(FeedbackEngine(self.root), approve)
        self.addAsyncCleanup(session.close)
        self.providers = session.provider
        first = await self.check("file.py", "bad")
        self.assertEqual(first.findings[0].message, "Wrong type")
        await self.providers.query("hover", "file.py", 1, 2)
        self.assertEqual(self.approvals[0], self.approvals[1])
        self.assertEqual((self.root / "launches").read_text(), "start\n")

        script.write_text(SERVER.replace("Wrong type", "New diagnostic"))
        second = await self.check("file.py", "bad")
        self.assertNotEqual(self.approvals[1], self.approvals[2])
        self.assertEqual(second.findings[0].message, "New diagnostic")
        script.write_text(SERVER.replace('{"method": method}', '{"method": "new hover"}'))
        self.assertIn("new hover", await self.providers.query("hover", "file.py", 1, 2))
        self.assertEqual((self.root / "launches").read_text(), "start\n" * 3)
