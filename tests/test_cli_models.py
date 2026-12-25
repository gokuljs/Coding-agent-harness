import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from coding_agent import cli, settings


class ModelSelection(unittest.TestCase):
    def invoke(self, env, *args):
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(cli, "load_settings", return_value=env), redirect_stdout(output), redirect_stderr(errors):
            code = cli.main(["models", *args])
        return code, output.getvalue(), errors.getvalue()

    @patch("coding_agent.providers.OpenAIProvider")
    def test_full_catalog_without_default_model(self, provider):
        async def catalog():
            for name in ("gpt-5-mini", "custom", "embedding"):
                yield SimpleNamespace(id=name)

        provider.return_value.client.__aenter__.return_value.models.list = catalog
        result = self.invoke({"CODING_AGENT_PROVIDER": "openai", "OPENAI_API_KEY": "fake"})
        self.assertEqual(result, (0, "gpt-5-mini\ncustom\nembedding\n", ""))
        provider.assert_called_once_with(base_url="https://api.openai.com/v1", api_key="fake")

    @patch("coding_agent.providers.OpenAIProvider")
    def test_missing_key_and_other_provider_make_no_openai_request(self, provider):
        code, _, error = self.invoke({"CODING_AGENT_PROVIDER": "openai"})
        self.assertEqual(code, 2)
        self.assertIn("OPENAI_API_KEY", error)
        code, _, error = self.invoke({"OPENAI_API_KEY": "fake"}, "--provider", "openrouter")
        self.assertEqual(code, 2)
        self.assertNotIn("fake", error)
        provider.assert_not_called()

    @patch("coding_agent.providers.OpenAIProvider", side_effect=ValueError("secret"))
    def test_api_errors_hide_private_messages(self, provider):
        code, out, err = self.invoke({"CODING_AGENT_PROVIDER": "openai", "OPENAI_API_KEY": "fake"})
        self.assertEqual((code, out), (1, ""))
        self.assertNotIn("secret", err)

    @patch.object(settings, "read_profile", return_value={})
    def test_settings_come_from_cipher_and_shell(self, _profile):
        with TemporaryDirectory() as root, patch.object(settings, "CHECKOUT", Path(root)):
            (Path(root) / ".env").write_text("CODING_AGENT_PROVIDER=openai\nOPENAI_API_KEY=file\n")
            with patch.dict("os.environ", {"OPENAI_API_KEY": "shell"}, clear=True):
                self.assertEqual(settings.load_settings(), {"CODING_AGENT_PROVIDER": "openai", "OPENAI_API_KEY": "shell"})
