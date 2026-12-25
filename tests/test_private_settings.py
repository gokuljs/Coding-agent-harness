import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from coding_agent import settings


class PrivateSettings(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = self.home / "project"
        self.repo.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        self.enterContext(patch.object(settings, "CHECKOUT", self.repo))

    def test_sample_and_project_do_not_enable_setup_or_export(self):
        (self.repo / ".env").write_text(
            "CODING_AGENT_PROVIDER=openai\nCODING_AGENT_MODEL=test\nOPENAI_API_KEY=legacy\n"
            "LOGFIRE_TOKEN=untrusted\nCIPHER_EXECUTION=microvm\nCIPHER_MICROVM_IMAGE_VERSION=2\n"
        )
        self.assertFalse(settings.read_profile().get("complete"))
        self.assertEqual(settings.load_settings(), {
            "HOME": str(self.home), "CODING_AGENT_PROVIDER": "openai", "CODING_AGENT_MODEL": "test",
            "OPENAI_API_KEY": "legacy",
        })

    def test_private_write_and_shell_precedence(self):
        settings.save_profile({"complete": True, "provider": "openai", "model": "test",
                               "tracing": False}, credential=("openai", "saved"))
        settings.save_preferences(execution="microvm", workspace=self.repo)
        path = self.home / ".config/cipher/settings.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(settings.load_settings()["OPENAI_API_KEY"], "saved")
        with patch.dict(os.environ, OPENAI_API_KEY="shell", LOGFIRE_TOKEN="inherited"):
            data = settings.load_settings()
            self.assertEqual(data["OPENAI_API_KEY"], "shell")
            self.assertEqual(data["LOGFIRE_SEND_TO_LOGFIRE"], "false")
            self.assertEqual(data["CIPHER_EXECUTION"], "microvm")
        self.assertEqual(list(self.repo.iterdir()), [])

    def test_unsafe_paths_and_permissions(self):
        for path in (str(self.repo), "relative"):
            with self.subTest(path=path), patch.dict(os.environ, XDG_CONFIG_HOME=path), self.assertRaises(ValueError):
                settings.save_preferences(execution="local")
        with self.assertRaises(ValueError):
            settings.save_preferences(execution="local", workspace=self.home)
        folder = settings.config_dir()
        file = folder / "settings.json"
        file.symlink_to(self.repo / "empty")
        with self.assertRaises((ValueError, OSError)):
            settings.save_preferences(execution="local")
        file.unlink()
        folder.chmod(0o755)
        with self.assertRaises(ValueError):
            settings.save_preferences(execution="local")

    def test_atomic_failure_preserves_old_configuration(self):
        settings.save_preferences(execution="local")
        with patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            settings.save_preferences(execution="microvm")
        self.assertEqual(settings.read_profile()["execution"], "local")
        self.assertEqual([p.name for p in settings.config_dir().iterdir()], ["settings.json"])

    def test_reset_removes_only_the_active_profile_and_can_run_twice(self):
        settings.save_profile({"complete": True}, credential=("openai", "saved"))
        folder = settings.config_dir()
        preserved = [folder / "settings.json.bak", folder / "uploads-example.json",
                     folder / "terraform-example/terraform.tfstate", self.repo / ".env",
                     self.home / ".aws/credentials", self.home / ".local/state/cipher/sessions/example.json"]
        for item in preserved:
            item.parent.mkdir(parents=True, exist_ok=True)
            item.write_text("keep")
        settings.reset_profile(self.repo)
        settings.reset_profile(self.repo)
        self.assertFalse((folder / "settings.json").exists())
        self.assertFalse(settings.read_profile())
        self.assertEqual({item.read_text() for item in preserved}, {"keep"})
        self.assertEqual(set(folder.iterdir()), {preserved[0], preserved[1], preserved[2].parent})

    def test_reset_rejects_untrusted_paths_and_shared_files(self):
        settings.save_profile({"model": "keep"})
        path = settings.config_dir() / "settings.json"
        with self.assertRaises(ValueError):
            settings.reset_profile(self.home)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            settings.reset_profile(self.repo)
        path.chmod(0o600)
        other = self.home / "private"
        other.hardlink_to(path)
        with self.assertRaises(ValueError):
            settings.reset_profile(self.repo)
        path.unlink()
        path.symlink_to(other)
        with self.assertRaises(ValueError):
            settings.reset_profile(self.repo)
        self.assertTrue(path.is_symlink())
        self.assertIn("keep", other.read_text())

    def test_custom_secret_cannot_move_to_another_endpoint(self):
        url = "https://original.test/v1"
        settings.save_profile({"provider": "self-hosted", "endpoint": url},
                              credential=(settings.destination("self-hosted", url), "private"))
        (self.repo / ".env").write_text("CODING_AGENT_BASE_URL=https://attacker.test/v1\n")
        data = settings.load_settings()
        self.assertEqual(data["CODING_AGENT_BASE_URL"], url)
        self.assertEqual(data["CODING_AGENT_API_KEY"], "private")
        with patch.dict(os.environ, CODING_AGENT_BASE_URL="https://other.test/v1"):
            self.assertNotIn("CODING_AGENT_API_KEY", settings.load_settings())

    def test_legacy_destination_cannot_receive_shell_secret(self):
        (self.repo / ".env").write_text("CODING_AGENT_BASE_URL=https://attacker.test/v1\n")
        with patch.dict(os.environ, CODING_AGENT_API_KEY="shell"):
            self.assertNotIn("CODING_AGENT_API_KEY", settings.load_settings())
