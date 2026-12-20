"""These checks use no external registry, DNS service, or AWS account."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coding_agent import microvm_registry as registry


class RegistryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.config = self.root / ".config/cipher/registries.toml"
        self.config.parent.mkdir(parents=True)
        self.project = self.workspace / "registries.toml"
        self.project.write_text('[registries]\nnpm=["https://untrusted.example"]\n')
        self.project.chmod(0o600)

    def test_public_defaults_admit_only_package_reads(self):
        origins = registry.personal_registries(self.workspace, home=self.root)
        for url in (
            "https://registry.npmjs.org/lodash",
            "https://registry.npmjs.org/@scope%2fdependency",
            "https://registry.npmjs.org/@scope/dependency/-/dependency-3.1.0.tgz",
            "https://pypi.org/simple/requests/",
            "https://files.pythonhosted.org/packages/aa/00/1212/my-package.whl",
            "https://index.crates.io/se/rd/serde",
            "https://static.crates.io/crates/serde/serde-1.0.0.crate",
            "https://proxy.golang.org/example.org/mod/@v/v0.1.0.mod",
            "https://proxy.golang.org/example.org/mod/@v/list",
            "https://proxy.golang.org/sumdb/sum.golang.org/supported",
            "https://proxy.golang.org/sumdb/sum.golang.org/lookup/example.org/mod@v1.0.0",
            "https://proxy.golang.org/sumdb/sum.golang.org/tile/8/1/x101/080.p/2",
        ):
            with self.subTest(url=url):
                registry.package_kind(origins, url)
        for url in (
            "http://registry.npmjs.org/pkg", "https://registry.npmjs.org/login?data=foo",
            "https://registry.npmjs.org/-/user", "https://registry.npmjs.org/../user",
            "https://registry.npmjs.org/%2e%2e", "https://registry.npmjs.org/%2F%2Fbad",
            "https://registry.npmjs.org/abc/anything", "https://user@registry.npmjs.org/pkg",
            "https://registry.npmjs.org:8080/pkg", "https://registry.npmjs.org.example/pkg",
            "https://pypi.org/account", "https://files.pythonhosted.org/login",
            "https://crates.io/me", "https://proxy.golang.org/anything",
            "https://proxy.golang.org/sumdb/other.org/supported",
            "https://untrusted.example/pkg", "https://registry.npmjs.org/pkg\n",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                registry.package_kind(origins, url)

    def test_only_personal_settings_can_extend_a_registry(self):
        with patch.dict(os.environ, HOME=str(self.workspace), CIPHER_REGISTRIES=str(self.project)):
            self.config.write_text('[registries]\nnpm=["https://mirror.example"]\n')
            self.config.chmod(0o600)
            origins = registry.personal_registries(self.workspace, home=self.root)
            self.assertEqual(registry.package_kind(origins, "https://mirror.example/pkg"), "npm")
            with self.assertRaises(ValueError):
                registry.package_kind(origins, "https://mirror.example/simple/pip/")
            self.assertNotIn("untrusted.example", origins)
            self.assertNotIn("mirror.example", registry.personal_registries(self.root, home=self.root))

    def test_symlinks_and_writable_config_never_grant_access(self):
        self.config.symlink_to(self.project)
        with self.assertRaises(ValueError):
            registry.personal_registries(self.workspace, home=self.root)
        self.config.unlink()
        self.config.write_text(self.project.read_text())
        self.config.chmod(0o666)
        with self.assertRaises(ValueError):
            registry.personal_registries(self.workspace, home=self.root)

    def test_settings_reject_unknown_managers_paths_and_credentials(self):
        for line in ('other=["https://evil.example"]', 'npm=["https://my-token@evil.example"]',
                     'go=["http://example.org"]', 'pypi=["https://example.org/other"]'):
            self.config.write_text(f'[registries]\n{line}\n')
            self.config.chmod(0o600)
            with self.subTest(line=line), self.assertRaises(ValueError):
                registry.personal_registries(self.workspace, home=self.root)
