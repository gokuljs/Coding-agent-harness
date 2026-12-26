"""One private setup request over stdin. No agent, workspace tools or trace exporter."""

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .settings import KEYS, credential_for, destination, load_settings, read_profile, save_profile


# Offline suggestions only. Access and tool support are checked independently.
CATALOGS = {
    "openai": ["gpt-5-mini", "gpt-5", "gpt-4.1"],
    "anthropic": ["claude-sonnet-4-6", "claude-opus-4-6", "claude-haiku-4-5"],
    "google": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-3-flash-preview"],
    "openrouter": ["openai/gpt-5-mini", "anthropic/claude-sonnet-4.6", "google/gemini-2.5-flash"],
    "modal": ["my-model.us-west.modal.direct", "my-model.eu-west.modal.direct"],
    "self-hosted": ["local-model", "qwen3-coder"],
}


class SetupError(ValueError):
    """An actionable, display-safe explanation."""


def _field(data, name, default=""):
    value = data.get(name, default)
    if not isinstance(value, str) or len(value) > 8192 or not value.isprintable():
        raise SetupError("Enter a single line for each field.")
    return value.strip()


def _model_id(name, secrets):
    return (isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_.:/@+-]{1,256}", name)
            and not any(value and value in name for value in secrets))


def _endpoint(url):
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("https", "http") and parts.hostname and parts.port != 0
                and parts.username is None and not any(c in url for c in " ?#\\") and url.isprintable()):
            return url.rstrip("/")
    except ValueError:
        pass
    return ""


def _status(profile, env):
    provider = env.get("CODING_AGENT_PROVIDER", "").lower()
    provider = provider if provider in KEYS else "openai"
    endpoint = _endpoint(env.get("CODING_AGENT_BASE_URL", ""))
    region = env.get("MODAL_REGION", "us-west")
    if region not in ("us-west", "eu-west"):
        region = "us-west"
    secrets = [env.get(name) for name in [*KEYS.values(), "LOGFIRE_TOKEN"]]
    model = env.get("CODING_AGENT_MODEL", "")
    if not _model_id(model, secrets):
        model = ""
    if any(key and key in endpoint for key in secrets):
        endpoint = ""
    credentials = [name for name, key in KEYS.items() if env.get(key)]
    has_token = bool(env.get("LOGFIRE_TOKEN", "").strip())
    deployment = profile.get("aws_deployment") or env.get("CIPHER_MICROVM_PROFILES") or (
        env.get("CIPHER_MICROVM_IMAGE_ARN") and env.get("CIPHER_MICROVM_IMAGE_VERSION"))
    return {
        "complete": bool(profile.get("complete") and model and (
            endpoint if provider == "self-hosted" else provider in credentials)),
        "provider": provider, "model": model, "region": region, "endpoint": endpoint,
        "execution": "microvm" if env.get("CIPHER_EXECUTION") == "microvm" else "local",
        "sandboxConfigured": bool(deployment),
        "sandboxPending": env.get("CIPHER_EXECUTION") == "microvm" and not deployment,
        "tracing": bool(profile.get("tracing") and has_token
                        and env.get("LOGFIRE_SEND_TO_LOGFIRE", "").lower() not in ("false", "0", "off", "no")),
        "credentials": credentials, "logfireAvailable": has_token, "catalogs": CATALOGS.copy(),
    }


def _trace_options(request, env):
    if request.get("tracing") is False:
        return {"tracing": False}
    if request.get("tracing") is not True:
        raise SetupError("Choose whether to export traces.")
    token = _field(request, "token")
    if not (token or env.get("LOGFIRE_TOKEN", "").strip()):
        raise SetupError("Enter a personal Logfire write token or choose Skip.")
    if token and os.environ.get("LOGFIRE_TOKEN") and os.environ["LOGFIRE_TOKEN"] != token:
        raise SetupError("Unset LOGFIRE_TOKEN in your shell before replacing the token.")
    return {"tracing": True, **({"logfire_token": token} if token else {})}


async def handle(request: dict) -> dict:
    if request.get("action") in ("save", "trace"):
        from .session_store import lifecycle
        with lifecycle(profile=True, workspace=Path(_field(request, "workspace")).resolve()):
            return await _handle(request)
    return await _handle(request)


async def _handle(request: dict) -> dict:
    workspace = Path(_field(request, "workspace")).resolve()
    action = request.get("action")
    if action in {"reset", "reset_preview"}:
        from .reset import reset_all, reset_warning
        from .workspace_identity import SessionError

        try:
            if action == "reset_preview":
                return {**_status({}, {}), "resetWarning": reset_warning(workspace)}
            reset_all(workspace)
        except SessionError as error:
            raise SetupError(str(error)) from None
        except (OSError, ValueError):
            raise SetupError("Reset could not finish. Check the private data directories and retry.") from None
        return _status({}, load_settings())
    profile = read_profile(workspace)
    env = load_settings()
    state = _status(profile, env)
    if action == "status":
        return state
    if action == "trace":
        save_profile(_trace_options(request, env), workspace=workspace)
        return _status(read_profile(workspace), load_settings())
    if action not in ("refresh", "verify", "save"):
        raise SetupError("Unknown setup request.")

    provider = _field(request, "provider", state["provider"])
    model = _field(request, "model", state["model"])
    region = _field(request, "region", state["region"])
    endpoint = _endpoint(_field(request, "endpoint", state["endpoint"]))
    if provider not in KEYS:
        raise SetupError("Choose a provider.")
    if provider == "modal" and region not in ("us-west", "eu-west"):
        raise SetupError("Choose the region of your Modal model.")
    if provider == "self-hosted" and not endpoint:
        raise SetupError("Use an HTTP or HTTPS API URL with no credentials, query or fragment.")
    supplied = _field(request, "key")
    key = supplied or credential_for(profile, provider, endpoint, region)
    if not key and provider != "self-hosted":
        raise SetupError("Enter a credential for the selected provider.")
    if action != "refresh" and not _model_id(model, [key, env.get("LOGFIRE_TOKEN")]):
        raise SetupError("Enter a valid model ID.")
    candidate = {**env, "CODING_AGENT_PROVIDER": provider, "CODING_AGENT_MODEL": model,
                 "CODING_AGENT_BASE_URL": endpoint, "MODAL_REGION": region, KEYS[provider]: key}

    if action == "save":
        # The UI sends this only after verification and the user's final selection.
        changes = {"provider": provider, "model": model, "complete": True}
        if provider == "self-hosted":
            changes["endpoint"] = endpoint
        if provider == "modal":
            changes["region"] = region
        if "execution" in request:
            if request["execution"] not in ("local", "microvm"):
                raise SetupError("Choose Local or AWS.")
            changes["execution"] = request["execution"]
        if "tracing" in request:
            changes.update(_trace_options(request, env))
        for name in ("CODING_AGENT_PROVIDER", "CODING_AGENT_MODEL", KEYS[provider],
                     *(["CODING_AGENT_BASE_URL"] if provider == "self-hosted" else []),
                     *(["MODAL_REGION"] if provider == "modal" else [])):
            if name in os.environ and os.environ[name] != candidate[name]:
                raise SetupError(f"Unset {name} in your shell to override it here.")
        credential = (destination(provider, endpoint, region), key) if supplied else None
        save_profile(changes, credential=credential, workspace=workspace)
        return _status(read_profile(workspace), load_settings())

    # Keep the network SDKs off the immediate launch path.
    from .providers import ProviderConfigurationError, access_error, available_models, verify_model

    if action == "verify":
        try:
            await verify_model(candidate)
        except ProviderConfigurationError as error:
            raise SetupError(str(error)) from None
        return state
    try:
        async with asyncio.timeout(12):
            available = await available_models(candidate)
    except Exception as error:
        state["notice"] = "Could not refresh models. " + access_error(error)
        return state
    safe = [name for name in available if _model_id(name, [key, env.get("LOGFIRE_TOKEN")])]
    if safe:
        state["catalogs"][provider] = list(dict.fromkeys(safe))[:2000]
    else:
        state["notice"] = "No models listed. Check the selected region or enter a model ID."
    return state


def main():
    try:
        raw = sys.stdin.buffer.read(65_537)
        if len(raw) > 65_536 or not isinstance(request := json.loads(raw), dict):
            raise SetupError("Invalid setup request.")
        result = asyncio.run(handle(request))
    except SetupError as error:
        result = {"error": str(error)}
    except (OSError, ValueError):
        result = {"error": "Check the request and your private Cipher configuration directory."}
    except Exception:
        result = {"error": "Could not finish setup. Try again."}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
