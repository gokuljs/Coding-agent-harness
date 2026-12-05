import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.tools import ToolDefinition

from coding_agent.providers import ProviderConfigurationError, configured_model


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_routes_share_the_same_request_contract(self):
        routes = (
            ("openai", "test-model", {"OPENAI_API_KEY": "test"}, OpenAIResponsesModel),
            ("anthropic", "test-model", {"ANTHROPIC_API_KEY": "test"}, AnthropicModel),
            ("openrouter", "openai/test-model", {"OPENROUTER_API_KEY": "test"}, OpenRouterModel),
            ("self-hosted", "test-model", {"CODING_AGENT_BASE_URL": "http://localhost:8000/v1"}, OpenAIChatModel),
        )
        messages = [ModelRequest.user_text_prompt("Please read the README.")]
        tools = [ToolDefinition(name="read")]
        response = ModelResponse(parts=[TextPart("Response")])

        for provider, name, configuration, model_type in routes:
            with self.subTest(provider=provider):
                model = configured_model({
                    "CODING_AGENT_PROVIDER": provider,
                    "CODING_AGENT_MODEL": name,
                    **configuration,
                })
                with patch("coding_agent.providers.model_request", new=AsyncMock(return_value=response)) as request:
                    self.assertIs(await model.request(messages, tools), response)

                selected_model, history = request.await_args.args
                self.assertIsInstance(selected_model, model_type)
                self.assertEqual(selected_model.model_name, name)
                self.assertIs(history, messages)
                self.assertEqual(request.await_args.kwargs["model_request_parameters"].function_tools, tools)

    async def test_startup_reads_dotenv_and_prefers_shell_settings(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            Path(".env").write_text(
                "CODING_AGENT_PROVIDER=openai\nCODING_AGENT_MODEL=file-model\nOPENAI_API_KEY=test\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"CODING_AGENT_MODEL": "shell-model"}, clear=True):
                model = configured_model()
            self.assertIsInstance(model._model, OpenAIResponsesModel)
            self.assertEqual(model._model.model_name, "shell-model")

    async def test_missing_configuration_explains_which_variable_to_set(self):
        with self.assertRaisesRegex(ProviderConfigurationError, "CODING_AGENT_PROVIDER"):
            configured_model({})
        with self.assertRaisesRegex(ProviderConfigurationError, "ANTHROPIC_API_KEY"):
            configured_model({"CODING_AGENT_PROVIDER": "anthropic", "CODING_AGENT_MODEL": "test-model"})
        with self.assertRaisesRegex(ProviderConfigurationError, "provider/model"):
            configured_model({"CODING_AGENT_PROVIDER": "openrouter", "CODING_AGENT_MODEL": "test-model"})

    async def test_bad_self_hosted_url_does_not_echo_secrets(self):
        with self.assertRaises(ProviderConfigurationError) as context:
            configured_model({
                "CODING_AGENT_PROVIDER": "self-hosted",
                "CODING_AGENT_MODEL": "test-model",
                "CODING_AGENT_BASE_URL": "https://user:private@example.com/v1",
            })
        self.assertNotIn("private", str(context.exception))
