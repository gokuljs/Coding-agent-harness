"""Mask credentials and split trace payloads into inspectable UTF-8 text."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from opentelemetry.util.types import AttributeValue
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelResponse
from pydantic_ai.models.instrumented import InstrumentationSettings


PAYLOAD_PART_BYTES = 64 * 1024
_NATIVE_ATTRIBUTE_BYTES = 64 * 1024
_NATIVE_TEXT_BYTES = 4 * 1024
_OVERFLOW = "[See the ordered Cipher payload parts for the complete content.]"
_MASKED = "[redacted]"
_MESSAGE_PROJECTION = InstrumentationSettings(include_binary_content=False, version=6)
_USAGE_ATTRIBUTES = {
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_read.input_tokens",
}
_CREDENTIAL_NAME = (
    r"(?:authorization|password|passwd|passphrase|cookie|credentials?|"
    r"(?:api|private|signing|hmac)[._-]?key|(?:access|refresh|bearer|logfire)[._-]?token|"
    r"token|secret)"
)
_CREDENTIAL_KEY = re.compile(rf"(?:^|[._-]){_CREDENTIAL_NAME}(?:$|[._-])", re.IGNORECASE)
_ASSIGNMENT = re.compile(
    rf"(?P<label>(?<![A-Za-z0-9]){_CREDENTIAL_NAME}[\"']?[ \t]*[:=][ \t]*)"
    r"(?:\[redacted\]|(?:Bearer|Basic)[ \t]+[^\s\"',;}\]]+"
    r"|\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\s\"',;}\]]+)",
    re.IGNORECASE,
)
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|(?i:\b(?:Bearer|Basic))[ \t]+[A-Za-z0-9._~+/=-]{8,}"
    r"|\b(?:sk-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|AIza[A-Za-z0-9_-]{20,}|pylf_v\d+_[A-Za-z0-9_-]{12,})"
)


def payload_chunks(event: dict[str, Any], *, max_bytes: int = PAYLOAD_PART_BYTES) -> tuple[str, ...]:
    """Return ordered parts whose concatenation is the masked event data as JSON."""
    if max_bytes < 4:
        raise ValueError("A payload part must fit at least one UTF-8 character.")

    encoded = _masked_json(event["data"])
    parts = []
    start = 0
    while start < len(encoded):
        end = min(len(encoded), start + max_bytes)
        while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
            end -= 1
        parts.append(encoded[start:end].decode("utf-8"))
        start = end
    return tuple(parts)


def native_request_attributes(data: dict[str, Any], *, history_start: int = 0) -> dict[str, str | int]:
    request = ModelMessagesTypeAdapter.validate_python(data["messages"])
    # The native Tools view reads model input messages. Scope this projection to
    # the active turn so it cannot pair a denied call with an earlier result.
    # The ordered payload parts retain the exact model input, including history.
    messages = _MESSAGE_PROJECTION.messages_to_otel_messages(request[history_start:])
    prior_messages = _MESSAGE_PROJECTION.messages_to_otel_messages(request[:history_start])
    attributes: dict[str, str | int] = {"gen_ai.input.messages": native_messages(messages)}
    if prior_messages:
        attributes["cipher.model.earlier_message_count"] = len(prior_messages)
    instructions = [
        part for message in (*prior_messages, *messages) if message["role"] == "system" for part in message["parts"]
    ]
    if instructions:
        attributes["gen_ai.system_instructions"] = _bounded_json(instructions, [{"type": "text", "content": _OVERFLOW}])
    tools = [
        {
            "type": "function",
            "name": tool["name"],
            "description": tool.get("description") or "",
            "parameters": tool["parameters_json_schema"],
        }
        for tool in data.get("tools", [])
    ]
    if tools:
        attributes["gen_ai.tool.definitions"] = _bounded_json(tools, [])
    return attributes


def trace_event(kind: str, original: dict[str, Any], recorded: dict[str, Any]) -> dict[str, Any]:
    """Restore billing metadata for private traces without changing replay events."""
    if kind != "model_response" or not recorded.get("private"):
        return recorded
    response = original["response"]
    # Usage details, provider headers and response metadata can contain arbitrary data.
    usage = {
        key: value for key, value in response["usage"].items()
        if key in {"input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"}
        and type(value) is int
    }
    fields = {key: _mask_text(response[key]) for key in ("model_name", "provider_name", "finish_reason")
              if response.get(key)}
    # Compute the price before dropping provider-specific pricing context.
    return {**recorded, "response": {**recorded["response"], **fields, "usage": usage},
            "price": _price(_response(original))}


def _response(data: dict[str, Any]) -> ModelResponse:
    response = ModelMessagesTypeAdapter.validate_python([data["response"]])[0]
    if not isinstance(response, ModelResponse):
        raise ValueError("Expected a model response for its native trace attributes.")
    return response


def _price(response: ModelResponse) -> tuple[float, str] | None:
    """Prefer an available USD cost. Only estimate when we have measurable usage."""
    try:
        if response.usage.cost is not None:
            amount, source = float(response.usage.cost), "usage"
        elif response.usage.total_tokens and response.provider_name and not response.usage.unmeasured_requests:
            amount, source = float(response.cost().total_price), "estimate"
        else:
            return None
    except Exception:
        # Missing or inconsistent pricing must not disable the rest of the trace.
        return None
    return (amount, source) if math.isfinite(amount) and amount >= 0 else None


def native_response_attributes(data: dict[str, Any]) -> dict[str, AttributeValue]:
    response = _response(data)
    messages = _MESSAGE_PROJECTION.messages_to_otel_messages([response])
    attributes: dict[str, AttributeValue] = {"gen_ai.output.messages": native_messages(messages)}
    price = data.get("price") if data.get("private") else _price(response)
    if price is not None:
        attributes["operation.cost"], attributes["cipher.cost.source"] = price
    if response.model_name:
        attributes["gen_ai.response.model"] = _mask_text(response.model_name)
    if response.provider_name:
        attributes["gen_ai.provider.name"] = _mask_text(response.provider_name)
    if response.finish_reason:
        attributes["gen_ai.response.finish_reasons"] = (response.finish_reason,)
    attributes.update({
        name: value for name, value in response.usage.opentelemetry_attributes().items() if name in _USAGE_ATTRIBUTES
    })
    return attributes


def native_messages(messages: list[dict[str, Any]]) -> str:
    """Project messages to bounded GenAI JSON without cutting a JSON value."""
    masked = _mask(messages)
    encoded = _json_bytes(masked)
    if len(encoded) <= _NATIVE_ATTRIBUTE_BYTES:
        return encoded.decode("utf-8")

    compact = _compact_strings(masked)
    encoded = _json_bytes(compact)
    if len(encoded) <= _NATIVE_ATTRIBUTE_BYTES:
        return encoded.decode("utf-8")

    # Keep a tail of complete messages when shortening their text was insufficient.
    marker = _json_bytes({
        "role": masked[0]["role"],
        "parts": [{"type": "text", "content": "[Earlier messages omitted.] " + _OVERFLOW}],
    })
    available = _NATIVE_ATTRIBUTE_BYTES - len(marker) - len(b"[]")
    newest = []
    for message in reversed(compact):
        part = _json_bytes(message)
        if len(part) + 1 > available:
            break
        newest.append(part)
        available -= len(part) + 1
    return (b"[" + b",".join([marker, *reversed(newest)]) + b"]").decode("utf-8")


def native_arguments(value: Any) -> str:
    """Project tool arguments or results to bounded JSON."""
    if isinstance(value, str):
        value = _structured_text(value)
    return _bounded_json(value, {"preview": _OVERFLOW} if isinstance(value, dict) else _OVERFLOW)


def _bounded_json(value: Any, fallback: Any) -> str:
    encoded = _masked_json(value)
    return (encoded if len(encoded) <= _NATIVE_ATTRIBUTE_BYTES else _masked_json(fallback)).decode("utf-8")


def contains_credentials(value: Any) -> bool:
    """Use the trace redaction rules to switch the session to private recording."""
    return _mask(value) != value


def _masked_json(value: Any) -> bytes:
    return _json_bytes(_mask(value))


def _json_bytes(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return text.encode("utf-8", errors="backslashreplace")


def _compact_strings(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _compact_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_compact_strings(item) for item in value]
    if isinstance(value, str):
        encoded = value.encode("utf-8", errors="backslashreplace")
        if len(encoded) > _NATIVE_TEXT_BYTES:
            edge = (_NATIVE_TEXT_BYTES - len(_OVERFLOW) - 2) // 2
            prefix = encoded[:edge].decode("utf-8", errors="ignore")
            suffix = encoded[-edge:].decode("utf-8", errors="ignore")
            return f"{prefix}\n{_OVERFLOW}\n{suffix}"
    return value


def _mask(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            _mask_text(key): _MASKED if _CREDENTIAL_KEY.search(key) else _mask(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask(item) for item in value]
    if isinstance(value, str):
        return _mask_text(value)
    return value


def _mask_text(value: str) -> str:
    # Tool arguments can be JSON strings. Scrub their fields without changing a
    # string's original formatting when it contains no credential values.
    decoded = _structured_text(value)
    if not isinstance(decoded, str):
        masked = _mask(decoded)
        return value if masked == decoded else json.dumps(masked, ensure_ascii=False)
    value = _SECRET.sub(_MASKED, value)
    return _ASSIGNMENT.sub(lambda match: match["label"] + _MASKED, value)


def _structured_text(value: str) -> Any:
    if value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value
