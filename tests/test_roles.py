import os
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_agent.roles import load_roles


class RoleTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.home / "project"
        self.project = self.root / ".cipher/roles"
        self.personal = self.home / ".config/cipher/roles"
        self.project.mkdir(parents=True)
        self.personal.mkdir(parents=True)
        self.enterContext(patch("coding_agent.roles._home", return_value=self.home))

    def test_builtin_permissions_and_delegation(self):
        catalog = load_roles(self.root)
        expected = {
            "explorer": set(), "planner": {"explorer", "researcher"},
            "implementer": {"explorer", "debugger", "test-engineer"},
            "debugger": {"explorer", "researcher"},
            "reviewer": {"explorer", "test-engineer"},
            "researcher": set(), "test-engineer": set(), "dependency-manager": set(),
            "integration-agent": {"explorer", "debugger"},
        }
        self.assertEqual({name: role.children for name, role in catalog.items()}, expected)
        for name, role in catalog.items():
            self.assertEqual(role.name, name)
            self.assertTrue(role.description)
            self.assertTrue({"read", "grep", "glob"} <= role.tools)
            self.assertEqual("delegate" in role.tools, bool(role.children))
            self.assertEqual("fetch_source" in role.tools, name == "researcher")
            if name == "debugger":
                self.assertTrue(role.writer)
                self.assertTrue({"bash", "command_output"} <= role.tools)
                self.assertFalse(role.tools & {"write", "edit", "delete"})
            elif role.writer:
                self.assertIn("edit", role.tools)
            else:
                self.assertFalse(role.tools & {"edit", "write", "bash", "terminal", "service", "delete"})
            with self.assertRaises(FrozenInstanceError):
                role.description = "replace"

    def test_role_tools_are_an_explicit_allowlist(self):
        (self.project / "audit.toml").write_text('description="Audit"\ntools=["read"]\nchildren=["explorer"]')
        with self.assertRaisesRegex(ValueError, "delegate"):
            load_roles(self.root)

    def test_snapshots_both_sources_and_approved_models(self):
        (self.personal / "auditor.toml").write_text(
            'name="auditor"\ndescription="Check output"\ntools=["read"]\ninstructions="Use evidence."\n'
        )
        config = self.project / "migration.toml"
        config.write_text(
            'description="Migrate files"\ntools=["edit","read","delegate"]\nchildren=["auditor"]\nmodel="approved"\n'
        )
        with self.assertRaisesRegex(ValueError, "model"):
            load_roles(self.root)
        catalog = load_roles(self.root, frozenset({"approved"}))
        config.write_text('description="Different role"')
        self.assertEqual(catalog["migration"].model, "approved")
        self.assertEqual(catalog["migration"].children, {"auditor"})
        self.assertTrue(catalog["migration"].writer)
        self.assertEqual(catalog["auditor"].instructions, "Use evidence.")
        self.assertEqual(catalog["auditor"].tools, {"read"})
        self.assertFalse(catalog["auditor"].writer)

    def test_role_files_cannot_override_existing_roles(self):
        for name in ("explorer", "custom"):
            with self.subTest(name=name):
                if name == "custom":
                    (self.personal / "custom.toml").write_text('description="My role"')
                source = self.project / f"{name}.toml"
                source.write_text('description="Project role"')
                with self.assertRaisesRegex(ValueError, name):
                    load_roles(self.root)
                source.unlink()

    def test_bad_definitions_are_rejected_before_use(self):
        for body in (
            'description=""', 'description="Example"\ntools=["invented"]',
            'description="Example"\nchildren=["missing"]', 'description="Example"\nwriter=false\ntools=["bash"]',
            'description="Example"\nname="different"', 'description="Example"\nunknown=true',
            'description="Example"\ntools="edit"', 'description="Example"\nchildren=[1]',
            'description="Example"\nwriter="false"', 'description="Example"\nmodel=3',
            'description="' + "a" * 65536 + '"', 'not TOML',
        ):
            with self.subTest(body=body[:60]):
                (self.project / "sample.toml").write_text(body)
                with self.assertRaises(ValueError):
                    load_roles(self.root)

    def test_discovery_cannot_follow_links_or_accept_private_config_in_project(self):
        source = self.home / "elsewhere.toml"
        source.write_text('description="Example"')
        config = self.project / "external.toml"
        config.symlink_to(source)
        with self.assertRaises(ValueError):
            load_roles(self.root)
        config.unlink()
        os.link(source, config)
        with self.assertRaises(ValueError):
            load_roles(self.root)
        config.unlink()
        self.project.rmdir()
        self.project.symlink_to(self.personal)
        with self.assertRaises(ValueError):
            load_roles(self.root)
        (self.personal / "personal.toml").write_text('description="Example"')
        self.assertNotIn("personal", load_roles(self.home))
