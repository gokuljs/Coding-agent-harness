"""Configure the provider at startup and expose one model request interface."""

import os
from collections.abc import Mapping
from dataclasses import replace
from urllib.parse import urlsplit

from pydantic_ai.direct import model_request
from pydantic_ai.messages import BinaryContent, ModelMessage, ModelRequest, ModelResponse, ToolReturnPart
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider
from pydantic_ai.providers.openrouter import OpenRouterProvider
from pydantic_ai.tools import ToolDefinition

from coding_agent.context.limits import ModelLimits
from coding_agent.settings import load_settings


class ProviderConfigurationError(ValueError):
    """The environment does not describe a usable model connection."""


class PydanticModelClient:
    def __init__(self, model: Model, limits: ModelLimits | None = None):
        self.limits = limits or ModelLimits(model.model_name)
        self._model = model
        # Provider defaults can be optimistic, especially for a self-hosted alias.
        self._vision = os.environ.get("CIPHER_MODEL_VISION") == "1" and model.profile.get("supports_image_input", False)

    def _with_screenshots(self, messages):
        if not messages or not isinstance(messages[-1], ModelRequest):
            return messages
        from .feedback.providers.browser import BrowserResult

        parts = list(messages[-1].parts)
        changed = False
        for index, part in enumerate(parts):
            if (isinstance(part, ToolReturnPart) and part.tool_name == "browser"
                    and isinstance(part.content, BrowserResult)):
                png, part.content.png = part.content.png, None
                content = str(part.content)
                if self._vision and png:
                    content = [content, BinaryContent(data=png, media_type="image/png")]
                parts[index] = replace(part, content=content)
                changed = True
        return [*messages[:-1], replace(messages[-1], parts=parts)] if changed else messages

    async def request(
        self, messages: list[ModelMessage], tools: list[ToolDefinition]
    ) -> ModelResponse:
        settings = {"timeout": 120}
        if self.limits.reserved:
            settings["max_tokens"] = self.limits.reserved
        return await model_request(
            self._model,
            self._with_screenshots(messages),
            model_request_parameters=ModelRequestParameters(function_tools=tools),
            model_settings=settings,
            instrument=False,
        )


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name, "").strip()
    if not value:
        raise ProviderConfigurationError(f"Set {name} before starting the agent.")
    return value


def _self_hosted_url(environment: Mapping[str, str]) -> str:
    url = _required(environment, "CODING_AGENT_BASE_URL")
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in ("http", "https")
            and parts.hostname
            and parts.username is None
            and not parts.query
            and not parts.fragment
        ):
            return url
    except ValueError:
        pass
    raise ProviderConfigurationError(
        "Set CODING_AGENT_BASE_URL to an HTTP or HTTPS API URL without credentials, a query, or a fragment."
    )


def _openai(environment: Mapping[str, str]) -> OpenAIProvider:
    return OpenAIProvider(
        base_url="https://api.openai.com/v1",
        api_key=_required(environment, "OPENAI_API_KEY"),
    )


async def available_models(environment: Mapping[str, str]) -> list[str]:
    provider = _required(environment, "CODING_AGENT_PROVIDER").lower()
    if provider != "openai":
        raise ProviderConfigurationError("Model discovery currently supports OpenAI only.")
    async with _openai(environment).client as client:
        return [model.id async for model in client.models.list()]


def configured_model(environment: Mapping[str, str] | None = None) -> PydanticModelClient:
    if environment is None:
        environment = load_settings()

    provider = _required(environment, "CODING_AGENT_PROVIDER").lower()
    if provider not in ("openai", "anthropic", "openrouter", "self-hosted"):
        raise ProviderConfigurationError(
            "Choose openai, anthropic, openrouter, or self-hosted for CODING_AGENT_PROVIDER."
        )
    name = _required(environment, "CODING_AGENT_MODEL")

    if provider == "openai":
        model = OpenAIResponsesModel(name, provider=_openai(environment))
    elif provider == "anthropic":
        model = AnthropicModel(
            name,
            provider=AnthropicProvider(
                base_url="https://api.anthropic.com",
                api_key=_required(environment, "ANTHROPIC_API_KEY"),
            ),
        )
    elif provider == "openrouter":
        upstream, separator, model_id = name.partition("/")
        if not (upstream and separator and model_id):
            raise ProviderConfigurationError(
                "Set CODING_AGENT_MODEL to an OpenRouter model ID in provider/model form."
            )
        model = OpenRouterModel(
            name,
            provider=OpenRouterProvider(
                base_url="https://openrouter.ai/api/v1",
                api_key=_required(environment, "OPENROUTER_API_KEY"),
            ),
        )
    else:
        model = OpenAIChatModel(
            name,
            provider=OpenAICompatibleProvider(
                "self-hosted",
                base_url=_self_hosted_url(environment),
                api_key=environment.get("CODING_AGENT_API_KEY", "").strip() or None,
            ),
        )

    # A compatible endpoint can load a familiar model with a much smaller window.
    # Never infer that deployment's capacity from the advertised model name.
    catalog = None
    if provider != "self-hosted" and not environment.get("CIPHER_CONTEXT_WINDOW", "").strip():
        catalog = model.context_window
    try:
        limits = ModelLimits.resolve(name, environment, catalog=catalog)
    except ValueError as error:
        raise ProviderConfigurationError(str(error)) from error
    return PydanticModelClient(model, limits)
