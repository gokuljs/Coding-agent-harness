"""Validate the produced runner bundle in an interpreter isolated from the checkout."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile


class ImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.package = Path(__file__).resolve().parents[2] / "sandbox" / "package.py"

    def bundle(self, profile):
        archive = self.tmp / (profile + ".zip")
        subprocess.run([sys.executable, str(self.package), str(archive), "--profile", profile],
                       check=True, capture_output=True)
        return archive

    def manifest(self, profile):
        with ZipFile(self.bundle(profile)) as archive:
            return json.loads(archive.read("coding_agent/image.json"))

    def test_base_is_reproducible_and_its_runner_smoke_runs_from_the_zip(self):
        archive = self.bundle("cipher-base")
        contents = archive.read_bytes()
        self.assertEqual(self.bundle("cipher-base").read_bytes(), contents)
        result = subprocess.run([sys.executable, "-I", "-c", """
import runpy, sys
sys.path.insert(0, sys.argv[1])
runpy.run_module("coding_agent.microvm_image", run_name="__main__")
""", str(archive)], cwd=self.tmp, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertEqual(status["profile"], "cipher-base")
        self.assertEqual(status["checks"], ["files", "bash", "processes"])

    def test_unknown_image_is_rejected_before_creating_a_bundle(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.bundle("other")
        self.assertFalse((self.tmp / "other.zip").exists())

    def test_python_bundle_selects_the_python_probe(self):
        self.assertEqual(self.manifest("cipher-python"), {"profile": "cipher-python", "layers": ["python"]})

    def test_web_bundle_selects_the_browser_probe_without_python_project_tools(self):
        self.assertEqual(self.manifest("cipher-web")["layers"], ["web"])

    def test_playwright_driver_dependencies_precede_the_browser_download(self):
        # Playwright's bundled Node needs libatomic.so.1 on AL2023 arm64.
        for profile in ("cipher-web", "cipher-fullstack"):
            with ZipFile(self.bundle(profile)) as archive:
                steps = archive.read("Dockerfile").decode().split("python3.12 -m playwright install")
                self.assertEqual(len(steps), 2)
                self.assertIn("libatomic", steps[0].split())

    def test_go_bundle_selects_its_toolchains(self):
        self.assertEqual(self.manifest("cipher-go")["layers"], ["go"])

    def test_go_linter_archive_is_verified_for_each_supported_architecture(self):
        for profile in ("cipher-go", "cipher-fullstack"):
            with ZipFile(self.bundle(profile)) as archive:
                contents = archive.read("Dockerfile").decode()
                self.assertNotIn("go install github.com/golangci", contents)
                setup = contents.split("go clean -cache -modcache", 1)[1]
                for machine, release in (("x86_64", "amd64"), ("aarch64", "arm64")):
                    self.assertRegex(setup, rf"{machine}\) arch={release}; checksum=[a-f0-9]{{64}} ")
                self.assertLess(setup.index("sha256sum --check"), setup.index("tar -xzf"))

    def test_rust_bundle_selects_its_toolchains(self):
        self.assertEqual(self.manifest("cipher-rust")["layers"], ["rust"])

    def test_fullstack_bundle_selects_its_toolchains(self):
        self.assertEqual(self.manifest("cipher-fullstack")["layers"], ["python", "web", "go", "rust"])

    def test_guest_caches_stay_outside_the_patch_without_hiding_original_sources(self):
        from coding_agent.microvm_runner import _snapshot
        from coding_agent.feedback.execution.processes import guest_environment

        root = self.tmp / "workspace"
        root.mkdir()
        environment = guest_environment(str(self.tmp / "home"), "cipher")
        for key in ("CARGO_TARGET_DIR", "RUFF_CACHE_DIR", "PYTHONPYCACHEPREFIX"):
            self.assertFalse(Path(environment[key]).is_relative_to(root))
        for path in ("target", ".pytest_cache", ".ruff_cache", "test-results", "playwright-report"):
            (root / path).mkdir()
            (root / path / "log").write_text("generated")
        (root / "target" / "source").write_text("keep")
        (root / "app.ts").write_text("changed")
        snapshot = _snapshot(root, {"target", "target/source"})
        self.assertEqual(sorted(snapshot), ["app.ts", "target/source"])
