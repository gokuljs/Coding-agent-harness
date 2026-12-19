import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from coding_agent.feedback.providers import ProviderSet


class BuildChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.commands = []
        self.providers = ProviderSet(self.root, SimpleNamespace(root=self.root), self.approve, self.execute)

    async def approve(self, argv, cwd, definitions):
        self.commands.append((argv, cwd))
        return True

    async def execute(self, argv, cwd):
        return SimpleNamespace(exit_code=0, timed_out=False, stdout="", stderr="", truncated=False)

    def builds(self, *files, event="edit_batch_completed"):
        return [check for check in self.providers.checks(event, frozenset(files)) if check.name.startswith("build:")]

    async def test_detects_changed_public_signature_without_building_for_an_internal_edit(self):
        (self.root / "pyproject.toml").touch()
        code = self.root / "a.py"
        code.write_text("def add(x):\n    return x + 1")
        self.builds("a.py", event="before_mutation")
        code.write_text("def add(x):\n    return x + 2")
        self.assertEqual(self.builds("a.py"), [])
        code.write_text("def add(x, y):\n    return x + y")
        check, = self.builds("a.py")
        self.assertEqual((await self.providers.run(check)).status, "passed")
        self.assertEqual(self.commands[0][0][0], "pyright")

    async def test_manifest_and_cross_module_changes_build_only_the_affected_package(self):
        for name in ("web", "api", "shared"):
            (self.root / name).mkdir()
        (self.root / "web/package.json").write_text('{"scripts":{"build":"tsc --build"}}')
        (self.root / "api/go.mod").touch()
        (self.root / "shared/Cargo.toml").touch()
        for paths, expected in (
            (["web/package.json"], ("npm", "run", "build")),
            (["api/main.go", "api/pkg/item.go"], ("go", "build")),
            (["shared/Cargo.toml"], ("cargo", "check")),
        ):
            check, = self.builds(*paths)
            await self.providers.run(check)
            argv, cwd = self.commands[-1]
            self.assertEqual(argv[:len(expected)], expected)
            self.assertEqual(cwd, self.root / paths[0].split("/")[0])

    async def test_manual_override_is_the_only_check_and_runs_on_completion(self):
        (self.root / ".cipher").mkdir()
        (self.root / ".cipher/feedback.toml").write_text(
            '[feedback]\ndiscovery="manual"\n[build]\ncommand=["custom", "build"]\ntrigger="always"\n'
        )
        (self.root / "pyproject.toml").touch()
        (self.root / "x.py").touch()
        check, = self.providers.checks("completion_requested", frozenset(["x.py"]))
        await self.providers.run(check)
        self.assertEqual(self.commands, [(("custom", "build"), self.root)])
