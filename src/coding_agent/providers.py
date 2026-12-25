"""Configure the provider at startup and expose one model request interface."""

import asyncio
import os
import re
from collections.abc import Mapping
from dataclasses import replace
from urllib.parse import urlsplit

from pydantic_ai.direct import model_request
from pydantic_ai.messages import BinaryContent, ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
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
from coding_agent.settings import KEYS, load_settings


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
            and parts.port != 0
            and url.isprintable() and not any(ch in url for ch in " ?#\\")
        ):
            return url
    except ValueError:
        pass
    raise ProviderConfigurationError(
        "Set CODING_AGENT_BASE_URL to an HTTP or HTTPS API URL without credentials, a query, or a fragment."
    )


def _provider(environment: Mapping[str, str]):
    name = _required(environment, "CODING_AGENT_PROVIDER").lower()
    if name not in KEYS:
        raise ProviderConfigurationError("Choose openai, anthropic, google, openrouter, modal or self-hosted.")
    if name == "self-hosted":
        return OpenAICompatibleProvider(
            name, base_url=_self_hosted_url(environment), api_key=environment.get(KEYS[name], "").strip() or None,
        )

    key = _required(environment, KEYS[name])
    if name == "openai":
        return OpenAIProvider(base_url="https://api.openai.com/v1", api_key=key)
    if name == "anthropic":
        return AnthropicProvider(base_url="https://api.anthropic.com", api_key=key)
    if name == "openrouter":
        return OpenRouterProvider(base_url="https://openrouter.ai/api/v1", api_key=key)
    if name == "google":
        from pydantic_ai.providers.google import GoogleProvider

        return GoogleProvider(base_url="https://generativelanguage.googleapis.com", api_key=key)

    region = environment.get("MODAL_REGION", "us-west")
    if region not in ("us-west", "eu-west"):
        raise ProviderConfigurationError("Choose a supported Modal region (us-west or eu-west).")
    return OpenAICompatibleProvider(name, base_url=f"https://inference.{region}.modal.direct/v1", api_key=key)


async def available_models(environment: Mapping[str, str]) -> list[str]:
    connection = _provider(environment)
    if environment["CODING_AGENT_PROVIDER"].strip().lower() == "google":
        async with connection.client.aio as client:
            return [model.name.removeprefix("models/") async for model in await client.models.list()
                    if model.name and (not model.supported_actions or "generateContent" in model.supported_actions)]
    async with connection.client as client:
        return [model.id async for model in client.models.list() if isinstance(model.id, str)]


def configured_model(environment: Mapping[str, str] | None = None) -> PydanticModelClient:
    if environment is None:
        environment = load_settings()
    provider = _required(environment, "CODING_AGENT_PROVIDER").lower()
    name = _required(environment, "CODING_AGENT_MODEL")
    if len(name) > 512 or not name.isprintable():
        raise ProviderConfigurationError("Enter a valid model ID.")
    connection = _provider(environment)
    if provider == "openai":
        model = OpenAIResponsesModel(name, provider=connection)
    elif provider == "anthropic":
        model = AnthropicModel(name, provider=connection)
    elif provider == "google":
        from pydantic_ai.models.google import GoogleModel

        model = GoogleModel(name.removeprefix("models/"), provider=connection)
    elif provider == "openrouter":
        upstream, _, model_id = name.partition("/")
        if not (upstream and model_id):
            raise ProviderConfigurationError("Set CODING_AGENT_MODEL to an OpenRouter model ID in provider/model form.")
        model = OpenRouterModel(name, provider=connection)
    else:
        if provider == "modal":
            region = environment.get("MODAL_REGION", "us-west")
            if not re.fullmatch(r"[a-z0-9-]+\." + re.escape(region) + r"\.modal\.direct", name):
                raise ProviderConfigurationError("Choose the Modal model hostname for the selected region.")
        model = OpenAIChatModel(name, provider=connection)

    # A compatible endpoint can load a familiar model with a much smaller window.
    # Never infer that deployment's capacity from the advertised model name.
    catalog = None
    if provider not in ("self-hosted", "modal") and not environment.get("CIPHER_CONTEXT_WINDOW", "").strip():
        catalog = model.context_window
    try:
        limits = ModelLimits.resolve(name, environment, catalog=catalog)
    except ValueError as error:
        raise ProviderConfigurationError(str(error)) from error
    return PydanticModelClient(model, limits)


def access_error(error: Exception) -> str:
    """Never return SDK messages, response bodies, URLs or credentials to the terminal."""
    code = getattr(error, "status_code", None) or getattr(error, "code", None)
    if isinstance(error, TimeoutError) or "timeout" in type(error).__name__.lower() or code in (408, 504):
        return "The provider timed out. Retry or check the endpoint."
    if code == 401 or "api_key_invalid" in str(error).lower():
        return "The provider rejected this credential. Enter a new key."
    if code in (403, 404):
        return "Model access denied or unavailable. Check the model ID, region and permissions."
    if code == 429:
        return "Provider rate limit reached. Check your quota or try again later."
    if code in (400, 422):
        return "The provider rejected the request. Check the model ID and tool support."
    return "Could not connect to this model. Check the endpoint and try again."


async def verify_model(environment: Mapping[str, str]) -> None:
    """Make one synthetic tool request. Never include workspace data or execute a tool."""
    probe = ToolDefinition(name="check_access", description="Confirm access to this model.",
                           parameters_json_schema={"type": "object", "properties": {}, "additionalProperties": False})
    try:
        client = configured_model(environment)
        async with asyncio.timeout(35), client._model as model:
            answer = await model_request(
                model, [ModelRequest.user_text_prompt("Call check_access once with no arguments.")],
                model_request_parameters=ModelRequestParameters(function_tools=[probe]),
                model_settings={"timeout": 30, "max_tokens": 512}, instrument=False,
            )
    except ProviderConfigurationError:
        raise
    except Exception as error:
        raise ProviderConfigurationError(access_error(error)) from None
    if not any(isinstance(part, ToolCallPart) and part.tool_name == "check_access" for part in answer.parts):
        raise ProviderConfigurationError("Could not confirm tool support. Retry or choose a model with tool calling.")
