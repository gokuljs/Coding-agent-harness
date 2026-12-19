import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from coding_agent.feedback.providers import ProviderSet


class LintTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.commands = []
        self.result = SimpleNamespace(stdout="", stderr="", exit_code=0, timed_out=False, truncated=False)
        self.providers = ProviderSet(self.root, SimpleNamespace(root=self.root), self.authorize, self.execute)
        self.addAsyncCleanup(self.providers.close)

    async def authorize(self, argv, cwd, definitions):
        self.commands.append((argv, cwd, definitions))
        return True

    async def execute(self, argv, cwd):
        return self.result

    async def lint(self, *paths):
        check, = [c for c in self.providers.checks("edit_batch_completed", frozenset(paths))
                  if c.name.startswith("lint:")]
        return await self.providers.run(check)

    async def test_ruff_lints_batch_once_and_preserves_rule_and_location(self):
        config = self.root / "pyproject.toml"
        config.write_text("[tool.ruff]\nfix = true\n")
        item = {"code": "F401", "location": {"row": 12, "column": 4}, "message": "Unused import",
                "filename": str(self.root / "a.py")}
        self.result.stdout = json.dumps([item, item])
        self.result.exit_code = 1
        report = await self.lint("a.py", "b.py")
        (argv, cwd, definitions), = self.commands
        self.assertEqual(argv[0], "ruff")
        self.assertIn("--no-fix", argv)
        self.assertEqual(cwd, self.root)
        self.assertIn(config, definitions)
        self.assertEqual(report.status, "failed")
        violation, = report.findings
        self.assertEqual((violation.code, violation.path, violation.line, violation.column), ("F401", "a.py", 12, 4))

    async def test_automatic_lint_declines_explicit_file_fixes(self):
        (self.root / "pyproject.toml").touch()
        (self.root / ".cipher").mkdir()
        (self.root / ".cipher/feedback.toml").write_text('[lint]\ncommand=["ruff","check","--fix"]')
        self.assertEqual((await self.lint("x.py")).status, "denied")
        self.assertFalse(self.commands)

    async def test_eslint_warns_without_blocking_and_rechecks_after_edit(self):
        from coding_agent.feedback.engine import FeedbackEngine

        (self.root / "package.json").write_text("{}")
        (self.root / "eslint.config.mjs").touch()
        (self.root / ".cipher").mkdir()
        (self.root / ".cipher/feedback.toml").write_text("[tests]\nenabled=false\n[build]\nenabled=false\n")
        engine = FeedbackEngine(self.root, providers=[self.providers])
        self.addAsyncCleanup(engine.close)
        self.result.stdout = json.dumps([{"filePath": str(self.root / "app.js"), "messages": [
            {"line": 3, "column": 9, "ruleId": "no-debugger", "severity": 1, "message": "Debugger statement"}
        ]}])
        check, = await engine.dispatch("edit_batch_completed", ["app.js"])
        self.assertEqual(self.commands[0][0][0], "eslint")
        self.assertEqual(engine.state.results[check].status, "passed")
        finding, = engine.state.results[check].findings
        self.assertEqual((finding.code, finding.path, finding.severity), ("no-debugger", "app.js", "warning"))
        await engine.dispatch("file_changed", ["app.js"])
        self.assertEqual(engine.state.results[check].status, "stale")
        self.result.stdout = "[]"
        await engine.dispatch("edit_batch_completed", ["app.js"])
        self.assertFalse(engine.state.results[check].findings)
        self.assertEqual(len(self.commands), 2)

    async def test_biome_rule_uses_workspace_relative_path_and_byte_offsets(self):
        app = self.root / "app"
        app.mkdir()
        (app / "tsconfig.json").write_text("{}")
        (app / "biome.json").write_text("{}")
        self.result.stdout = json.dumps({"diagnostics": [{
            "category": "lint/style/example", "severity": "error", "description": "Invalid value",
            "location": {"path": {"file": "main.ts"}, "span": [5, 8], "sourceCode": "☃\n value"}
        }]})
        result = await self.lint("app/main.ts")
        self.assertEqual(self.commands[0][0][0], "biome")
        self.assertEqual(result.status, "failed")
        item, = result.findings
        self.assertEqual((item.path, item.line, item.column, item.code), ("app/main.ts", 2, 2, "lint/style/example"))

    async def test_go_linter_preserves_distinct_findings_with_equal_counts(self):
        (self.root / "go.mod").touch()
        self.result.exit_code = 1
        reports = []
        for name, message in (("errcheck", "Ignored error"), ("unused", "Dead code")):
            self.result.stdout = json.dumps({"Issues": [{"FromLinter": name, "Text": message,
                "Pos": {"Filename": "main.go", "Line": 9, "Column": 2}}]})
            reports.append(await self.lint("main.go"))
        self.assertEqual(self.commands[0][0][0], "golangci-lint")
        self.assertEqual([r.findings[0].code for r in reports], ["errcheck", "unused"])
        self.assertEqual(reports[1].findings[0].path, "main.go")

    async def test_clippy_keeps_only_the_primary_diagnostic_in_the_selected_crate(self):
        (self.root / "Cargo.toml").touch()
        package = self.root / "app"
        package.mkdir()
        (package / "Cargo.toml").touch()
        item = {"reason": "compiler-message", "message": {
            "message": "Wrong argument", "level": "error", "code": {"code": "E0308"},
            "spans": [
                {"file_name": "lib.rs", "line_start": 2, "column_start": 1, "is_primary": False},
                {"file_name": "lib.rs", "line_start": 7, "column_start": 4, "is_primary": True},
            ]
        }}
        self.result.stdout = "\n".join([json.dumps(item)] * 2)
        self.result.exit_code = 101
        report = await self.lint("app/lib.rs")
        self.assertEqual(self.commands[0][0][:2], ("cargo", "clippy"))
        self.assertEqual(self.commands[0][1], package)
        finding, = report.findings
        self.assertEqual((finding.code, finding.path, finding.line), ("E0308", "app/lib.rs", 7))
