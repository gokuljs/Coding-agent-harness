import io
import json
from contextlib import redirect_stdout, redirect_stderr
from types import SimpleNamespace
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from coding_agent import cli, providers, session_store, settings, setup


class Setup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir=str(self.home))))
        self.project = self.home / "project"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        self.enterContext(patch.object(settings, "CHECKOUT", self.project))
        self.candidate = dict(provider="openai", model="custom", key="test-key-private")

    async def send(self, action, **fields):
        return await setup.handle({"action": action, "workspace": str(self.project), **fields})

    async def test_offline_status_is_safe_with_inherited_credentials(self):
        with patch.dict(os.environ, OPENAI_API_KEY="test-key-private", LOGFIRE_TOKEN="personal-token"):
            status = await self.send("status")
            self.assertFalse(status["complete"])
            self.assertIn("openai", status["credentials"])
            self.assertEqual(len(status["catalogs"]), 6)
            self.assertNotIn("test-key-private", json.dumps(status))
            self.assertNotIn("personal-token", json.dumps(status))
            self.assertFalse(status["tracing"])

    async def test_unverified_model_refresh_is_optional_and_does_not_change_preferences(self):
        for value in ([], ["new", "test-key-private", "new", "bad\nline"], TimeoutError("test-key-private")):
            catalog = AsyncMock(side_effect=value) if isinstance(value, Exception) else AsyncMock(return_value=value)
            with patch.object(providers, "available_models", catalog):
                data = await self.send("refresh", **self.candidate)
                if value == [] or isinstance(value, Exception):
                    self.assertTrue(data["notice"])
                else:
                    self.assertEqual(data["catalogs"]["openai"], ["new"])
                self.assertNotIn("test-key-private", json.dumps(data))
                self.assertEqual(settings.read_profile(), {})

    async def test_failure_and_cancellation_preserve_previous_profile(self):
        settings.save_profile({"provider": "openai", "model": "original"})
        with patch.object(providers, "verify_model", side_effect=providers.ProviderConfigurationError("Rejected")):
            with self.assertRaisesRegex(ValueError, "Rejected"):
                await self.send("verify", **self.candidate)
        with patch.object(providers, "verify_model", return_value=None):
            result = await self.send("verify", **self.candidate)
            self.assertNotIn("test-key-private", json.dumps(result))
        self.assertEqual(settings.read_profile(), {"version": 1, "model": "original", "provider": "openai"})

    async def test_explicit_commit_then_skip_and_relaunch(self):
        with patch.dict(os.environ, LOGFIRE_TOKEN="inherited"):
            await self.send("save", **self.candidate, tracing=False, execution="local")
            self.assertEqual(settings.load_settings()["LOGFIRE_SEND_TO_LOGFIRE"], "false")
        result = await self.send("status")
        self.assertTrue(result["complete"])
        self.assertEqual(result["model"], "custom")
        self.assertNotIn("test-key-private", json.dumps(result))
        self.assertEqual(settings.load_settings()["OPENAI_API_KEY"], "test-key-private")
        await self.send("trace", tracing=True, token="token-to-protect")
        self.assertTrue((await self.send("status"))["tracing"])
        self.assertNotIn("token-to-protect", json.dumps(await self.send("status")))

    async def test_reset_preview_and_unconfirmed_cli_do_not_clear_anything(self):
        await self.send("save", **self.candidate)
        before = settings.read_profile()
        status = await self.send("reset_preview")
        self.assertTrue(status["resetWarning"])
        with patch.object(sys, "stdin", io.StringIO("y\n")), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertNotEqual(cli.main(["reset"]), 0)
        self.assertEqual(settings.read_profile(), before)
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value=""), \
                redirect_stdout(io.StringIO()):
            self.assertNotEqual(cli.main(["reset"]), 0)
        self.assertEqual(settings.read_profile(), before)

    async def test_cli_reset_and_setup_use_the_same_storage_lock(self):
        await self.send("save", **self.candidate)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with session_store.session_lock("a" * 32):
                with self.assertRaisesRegex(setup.SetupError, "session|open|running"):
                    await self.send("reset")
                self.assertNotEqual(cli.main(["reset", "--yes"]), 0)
                self.assertTrue(settings.read_profile())
            self.assertEqual(cli.main(["reset", "--legacy-only", "--yes"]), 0)
            self.assertTrue(settings.read_profile())
            self.assertEqual(cli.main(["reset", "--yes"]), 0)
            self.assertFalse(settings.read_profile())
            self.assertFalse((await self.send("status"))["complete"])

    async def test_reset_forgets_all_saved_credentials_and_reopens_setup(self):
        await self.send("save", **self.candidate, tracing=True, token="private-trace", execution="microvm")
        settings.save_profile({"aws_deployment": {"region": "us-east-1"}},
                              credential=("self-hosted:https://server.test", "private-model-key"))
        with patch.object(providers, "available_models") as refresh, patch.object(providers, "verify_model") as verify:
            status = await self.send("reset")
            refresh.assert_not_called()
            verify.assert_not_called()
        self.assertFalse(status["complete"])
        self.assertFalse(status["tracing"])
        self.assertFalse(status["logfireAvailable"])
        self.assertEqual(status["credentials"], [])
        self.assertEqual(status["model"], "")
        self.assertEqual(status["execution"], "local")
        self.assertEqual(settings.read_profile(), {})
        self.assertEqual(status, await self.send("status"))
        self.assertNotIn("private", json.dumps(status))
        with self.assertRaisesRegex(setup.SetupError, "credential"):
            await self.send("save", provider="openai", model="custom")

    async def test_reset_keeps_external_credentials_out_of_the_reply(self):
        await self.send("save", **self.candidate)
        (self.project / ".env").write_text("OPENAI_API_KEY=from-checkout\n")
        with patch.dict(os.environ, ANTHROPIC_API_KEY="from-shell"):
            result = await self.send("reset")
            self.assertFalse(result["complete"])
            self.assertEqual(set(result["credentials"]), {"openai", "anthropic"})
            self.assertNotIn("from-shell", json.dumps(result))
            self.assertNotIn("from-checkout", json.dumps(result))
            self.assertEqual(settings.load_settings()["OPENAI_API_KEY"], "from-checkout")
            self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "from-shell")

    async def test_changed_endpoint_cannot_reuse_saved_or_inherited_secret(self):
        with patch.dict(os.environ, CODING_AGENT_BASE_URL="https://one.test/v1", CODING_AGENT_API_KEY="protected"):
            with patch.object(providers, "verify_model", return_value=None) as call:
                await self.send("verify", provider="self-hosted", model="test", endpoint="https://two.test/v1")
                self.assertFalse(call.call_args.args[0]["CODING_AGENT_API_KEY"])

    def test_bad_input_has_no_output_side_channels(self):
        result = subprocess.run([sys.executable, "-m", "coding_agent.setup"], input=b'{"key":"test-key-private"',
                                capture_output=True, check=False)
        self.assertIn("error", json.loads(result.stdout))
        self.assertNotIn(b"test-key-private", result.stdout)
        self.assertEqual(result.stderr, b"")

    async def test_interrupted_aws_configuration_requires_a_deployment_or_explicit_local_choice(self):
        await self.send("save", **self.candidate, tracing=False, execution="microvm")
        self.assertTrue((await self.send("status"))["sandboxPending"])
        with patch.dict(os.environ, CIPHER_MICROVM_IMAGE_ARN="example", CIPHER_MICROVM_IMAGE_VERSION="1"):
            self.assertFalse((await self.send("status"))["sandboxPending"])
            self.assertTrue((await self.send("status"))["sandboxConfigured"])
        settings.save_preferences(execution="local")
        self.assertFalse((await self.send("status"))["sandboxPending"])
        self.assertFalse((await self.send("status"))["sandboxConfigured"])
