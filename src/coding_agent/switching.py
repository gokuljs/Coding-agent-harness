"""Continue a live chat on a verified model without restarting its workspace or guest."""

from copy import copy

from pydantic_ai.direct import check_resumable
from pydantic_ai.messages import (
    ModelResponse, SystemPromptPart, TextPart, ThinkingPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)

from .context.usage import TokenMeter, count_tokens
from .providers import configured_model
from .settings import KEYS, load_settings


def reviewed_destination(settings, request):
    provider = settings.get("CODING_AGENT_PROVIDER", "").strip().lower()
    model = settings.get("CODING_AGENT_MODEL", "").strip()
    if provider not in KEYS or request.get("provider") != provider or request.get("model") != model:
        return False
    if provider == "modal":
        return request.get("region") == settings.get("MODAL_REGION", "us-west")
    if provider == "self-hosted":
        return request.get("endpoint") == settings.get("CODING_AGENT_BASE_URL", "").rstrip("/")
    return True


def _candidate(settings, request):
    # A different setup window may have saved a new destination since this review.
    latest = load_settings()
    if not reviewed_destination(latest, request):
        raise ValueError
    provider, model = request["provider"], request["model"]
    # Refresh only model inputs. Keep the execution, trust, telemetry and spending
    # policy of this worker, including the shell-only specialist allowlist.
    new = {**settings, "CODING_AGENT_PROVIDER": provider, "CODING_AGENT_MODEL": model}
    for key in (KEYS[provider], "CODING_AGENT_BASE_URL", "MODAL_REGION"):
        if key in latest:
            new[key] = latest[key]
        else:
            new.pop(key, None)
    return new, configured_model(new)


def _compatible(client, messages):
    check_resumable(client._model, messages)
    pending = {}
    for message in messages:
        if isinstance(message, ModelResponse) and pending:
            raise ValueError
        for part in message.parts:
            if isinstance(part, ToolCallPart):
                if not part.tool_call_id or part.tool_call_id in pending:
                    raise ValueError
                pending[part.tool_call_id] = part.tool_name
            elif isinstance(part, ToolReturnPart):
                if pending.pop(part.tool_call_id, None) != part.tool_name or not isinstance(part.content, str):
                    raise ValueError
            elif not isinstance(part, (SystemPromptPart, UserPromptPart, TextPart, ThinkingPart)) or not isinstance(
                part.content, str
            ):
                # Provider-specific compaction, native calls and media cannot be
                # assumed portable. Never silently omit them from the conversation.
                raise ValueError
    if pending:
        raise ValueError


def switch_model(session, saved, settings, request):
    """The switch_model message is sent only after the user chooses Continue."""
    if request.get("type") != "switch_model" or request.get("choice", "continue") != "continue":
        raise ValueError("Choose Continue in /model to use this conversation.")
    supervisor = session._supervisor
    if (not saved or not supervisor or session._closed or session._specialist or session._task is not None
            or session._approval or session._command or session._prompts or session._in_turn):
        raise ValueError("Wait until the chat is idle before changing models.")
    try:
        replacement, client = _candidate(settings, request)
    except Exception:
        raise ValueError("Could not load the verified model. Review the destination again in /model.") from None

    # Prepare the exact prompt locally with the new catalog and memory budgets.
    # Shallow copies preserve pending suggestions, corrections and activated skills.
    preview = copy(session)
    try:
        meter = TokenMeter(client.limits)
        if session._project:
            project = preview._project = copy(session._project)
            project.memory = copy(project.memory)
            project.memory.token_budget = client.limits.memory_budget
            project.index = project.memory.index()
            project.skills = project.skills.fork(client.limits.skill_budget, count_tokens)
            preview._private |= project.private
        prepared = preview._prepare()
        _compatible(client, prepared.messages)
        context = meter.snapshot(prepared)
        measured = supervisor.spending.wrap(client)
    except Exception:
        raise ValueError("This history cannot continue on that model. Use Start fresh in /model.") from None
    if context["input_limit"] is not None and context["used"] > context["input_limit"]:
        raise ValueError("This chat exceeds the new model's input limit. Use /compact or Start fresh in /model.")

    provider, model = replacement["CODING_AGENT_PROVIDER"], replacement["CODING_AGENT_MODEL"]
    endpoint = replacement.get("CODING_AGENT_BASE_URL") if provider == "self-hosted" else None
    previous = saved.data
    try:
        saved.data = previous.model_copy(update={"provider": provider, "model": model, "endpoint": endpoint})
        saved.save(session)
    except Exception:
        saved.data = previous
        raise ValueError("Could not save the new model. This chat is still using the previous one.") from None

    settings.clear()
    settings.update(replacement)
    supervisor.settings = settings
    supervisor.model = client
    if hasattr(supervisor, "models"):
        supervisor.models[None] = client
    supervisor.spending._provider = provider
    session._model, session._meter = measured, meter
    session._project, session._private = preview._project, preview._private
    session._trace(lambda trace: trace.protect_settings(replacement))
    session._trace(lambda trace: trace.observe("model_switch", {
        "provider": provider, "model": model, "choice": "continue",
    }))
    session._send(context)
    if context["input_limit"] is None:
        session._send({"type": "warning", "message": "The new model's context limit is unknown. Use /compact if needed."})
