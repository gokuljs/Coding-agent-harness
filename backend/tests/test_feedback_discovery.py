import tempfile
import unittest
from pathlib import Path

from coding_agent.feedback.discovery import discover


class DiscoveryTests(unittest.TestCase):
    def test_discovery_reads_mixed_workspaces_without_executing_scripts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for name in ("pyproject.toml", "uv.lock", "app/tsconfig.json", "app/bun.lock",
                         "pkg/go.mod", "cli/Cargo.toml", "node_modules/vendor/package.json",
                         "app/playwright.config.ts", "Makefile"):
                path = root / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.touch()
            (root / "app/package.json").write_text('{"scripts":{"test":"touch marker"}}')
            (root / "alias").symlink_to(root / "app", target_is_directory=True)
            packages = discover(root)
            self.assertEqual(len(packages), 4)
            self.assertEqual({item.manager for item in packages}, {"uv", "bun", "go", "cargo"})
            web = next(item for item in packages if item.language == "typescript")
            self.assertEqual(web.root, root / "app")
            self.assertEqual(web.scripts, {"test": "touch marker"})
            self.assertIn(root / "app/playwright.config.ts", web.manifests)
            self.assertFalse(any(root.rglob("marker")))

    def test_malformed_or_linked_manifests_never_supply_scripts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "package.json").write_text("{")
            self.assertEqual(discover(root)[0].scripts, {})
            (root / "sub").mkdir()
            (root / "sub/package.json").symlink_to(root / "package.json")
            self.assertEqual(len(discover(root)), 1)
