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

    async def test_explicit_limits_apply_to_all_providers_and_to_the_reply(self):
        for provider, key in (
            ("openai", "OPENAI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY"),
            ("openrouter", "OPENROUTER_API_KEY"), ("self-hosted", "CODING_AGENT_BASE_URL"),
        ):
            model = configured_model({
                "CODING_AGENT_PROVIDER": provider, "CODING_AGENT_MODEL": "openai/test",
                key: "http://localhost/v1", "CIPHER_CONTEXT_WINDOW": "16000",
                "CIPHER_REPLY_TOKENS": "4000", "CIPHER_INPUT_LIMIT": "11000",
            })
            self.assertEqual(model.limits.input_limit, 11000)
            self.assertEqual(model.limits.memory_budget, 160)
            with patch("coding_agent.providers.model_request", new_callable=AsyncMock) as request:
                await model.request([ModelRequest.user_text_prompt("test")], [])
                self.assertEqual(request.await_args.kwargs["model_settings"]["max_tokens"], 4000)

    def test_self_hosted_alias_never_assumes_the_public_model_window(self):
        settings = {
            "CODING_AGENT_PROVIDER": "self-hosted", "CODING_AGENT_MODEL": "gpt-4o",
            "CODING_AGENT_BASE_URL": "http://localhost/v1",
        }
        limits = configured_model(settings).limits
        self.assertIsNone(limits.input_limit)
        self.assertEqual((limits.memory_budget, limits.skill_budget), (128, 128))
        for invalid in ("0", "-1", "bad", "4000"):
            with self.assertRaises(ProviderConfigurationError):
                configured_model({**settings, "CIPHER_CONTEXT_WINDOW": "4000", "CIPHER_REPLY_TOKENS": invalid})

    def test_deployment_wins_over_catalog_and_explicit_window_wins_over_both(self):
        from coding_agent.context.limits import ModelLimits

        self.assertEqual(ModelLimits.resolve("test", {}, deployment=4096, catalog=128000).capacity, 4096)
        limits = ModelLimits.resolve("test", {"CIPHER_CONTEXT_WINDOW": "16000"}, deployment=4096)
        self.assertEqual(limits.input_limit, 12000)
        large = ModelLimits.resolve("test", {}, catalog=300000)
        self.assertEqual((large.memory_budget, large.skill_budget), (2000, 3000))
