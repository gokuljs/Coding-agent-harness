import unittest
from unittest.mock import AsyncMock, patch

import httpx2
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from coding_agent import providers
from coding_agent.settings import KEYS


def configuration(name):
    return {"CODING_AGENT_PROVIDER": name, "CODING_AGENT_MODEL": {
        "modal": "my-model.eu-west.modal.direct", "openrouter": "vendor/name"
    }.get(name, "unlisted"), KEYS[name]: "fake", "MODAL_REGION": "eu-west",
            "CODING_AGENT_BASE_URL": "https://custom.test/v1"}


class ModelProviders(unittest.IsolatedAsyncioTestCase):
    async def test_all_six_adapters_discover_models_at_their_own_host(self):
        hosts = {"openai": "api.openai.com", "anthropic": "api.anthropic.com",
                 "openrouter": "openrouter.ai", "modal": "inference.eu-west.modal.direct",
                 "self-hosted": "custom.test", "google": "generativelanguage.googleapis.com"}
        for name, host in hosts.items():
            seen = []

            async def respond(transport, request):
                seen.append((request.url.host, request.url.path))
                body = {"data": [{"id": "my-model.eu-west.modal.direct"}]}
                if name == "google":
                    body = {"models": [{"name": "models/my-model.eu-west.modal.direct"}]}
                return httpx2.Response(200, json=body, request=request)

            with self.subTest(name=name), patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", respond):
                environment = configuration(name)
                found = await providers.available_models(environment)
                self.assertEqual(found, ["my-model.eu-west.modal.direct"])
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[0][0], host)
                self.assertTrue(seen[0][1].endswith("/models"))
                self.assertEqual(providers.configured_model(environment).limits.model,
                                 environment["CODING_AGENT_MODEL"])

    async def test_redirect_never_forwards_a_custom_secret(self):
        seen = []

        async def redirect(transport, request):
            seen.append(request.url.host)
            return httpx2.Response(307, headers={"location": "https://elsewhere.test/v1/models"}, request=request)

        with patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", redirect):
            with self.assertRaises(Exception):
                await providers.available_models(configuration("self-hosted"))
            with self.assertRaises(providers.ProviderConfigurationError):
                await providers.verify_model(configuration("self-hosted"))
        self.assertEqual(seen, ["custom.test", "custom.test"])

    async def test_wrong_modal_region_and_unsafe_urls(self):
        with self.assertRaises(providers.ProviderConfigurationError):
            providers.configured_model({**configuration("modal"), "MODAL_REGION": "us-west"})
        for url in ("https://user:secret@server/", "file:///tmp", "https://host/?key=secret",
                    "https://broken:90000", "https://host\\@evil", "https://host/path\nmore"):
            with self.subTest(url=url), self.assertRaises(providers.ProviderConfigurationError):
                providers.configured_model({**configuration("self-hosted"), "CODING_AGENT_BASE_URL": url})

    async def test_verify_without_workspace_messages_or_instrumentation(self):
        answer = ModelResponse([ToolCallPart("check_access", {})])
        with patch.object(providers, "model_request", new=AsyncMock(return_value=answer)) as request:
            await providers.verify_model(configuration("self-hosted"))
        self.assertFalse(request.call_args.kwargs["instrument"])
        messages = request.call_args.args[1]
        self.assertEqual(len(messages), 1)
        self.assertIn("check_access", messages[0].parts[0].content)
        self.assertNotIn("fake", str(messages))

    async def test_verify_distinguishes_failures_without_leaking_responses(self):
        for failure, label in ((ModelHTTPError(401, "m", "secret"), "credential"),
                               (ModelHTTPError(403, "m", "secret"), "access"),
                               (TimeoutError("secret"), "timed out"),
                               (ModelResponse([TextPart("secret")]), "tool")):
            probe = AsyncMock(side_effect=failure) if isinstance(failure, Exception) else AsyncMock(return_value=failure)
            with self.subTest(label=label), patch.object(providers, "model_request", probe):
                with self.assertRaises(providers.ProviderConfigurationError) as raised:
                    await providers.verify_model(configuration("self-hosted"))
                self.assertIn(label, str(raised.exception))
                self.assertNotIn("secret", str(raised.exception))
