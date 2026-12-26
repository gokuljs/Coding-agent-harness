"""Mask credentials and split trace payloads into inspectable UTF-8 text."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from opentelemetry.util.types import AttributeValue

from .redaction import mask
from .spending import _price, model_label

if TYPE_CHECKING:
    from pydantic_ai.messages import ModelResponse


PAYLOAD_PART_BYTES = 64 * 1024
_NATIVE_ATTRIBUTE_BYTES = 64 * 1024
_NATIVE_TEXT_BYTES = 4 * 1024
_OVERFLOW = "[See the ordered Cipher transcript parts for the complete content.]"
_USAGE_ATTRIBUTES = {
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_read.input_tokens",
}


def payload_chunks(messages: list, *, max_bytes: int = PAYLOAD_PART_BYTES) -> tuple[str, ...]:
    """Return ordered parts whose concatenation is the screened messages as JSON."""
    if max_bytes < 4:
        raise ValueError("A payload part must fit at least one UTF-8 character.")

    encoded = _masked_json(messages)
    parts = []
    start = 0
    while start < len(encoded):
        end = min(len(encoded), start + max_bytes)
        while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
            end -= 1
        parts.append(encoded[start:end].decode("utf-8"))
        start = end
    return tuple(parts)


def tool_definitions(tools: list[dict]) -> list[dict]:
    return [
        {"type": "function", "name": tool["name"], "description": tool.get("description") or "",
         "parameters": tool["parameters_json_schema"]}
        for tool in tools
    ]


def model_response(data: dict[str, Any]) -> ModelResponse:
    from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelResponse

    response = ModelMessagesTypeAdapter.validate_python([data["response"]])[0]
    if not isinstance(response, ModelResponse):
        raise ValueError("Expected a model response for its native trace attributes.")
    return response


def response_metrics(response: ModelResponse) -> dict[str, AttributeValue]:
    attributes: dict[str, AttributeValue] = {}
    price = _price(response)
    if price is not None:
        attributes["operation.cost"], attributes["cipher.cost.source"] = price
    if model := model_label(response.model_name):
        attributes["gen_ai.response.model"] = model
    if provider := model_label(response.provider_name):
        attributes["gen_ai.provider.name"] = provider
    if response.finish_reason:
        attributes["gen_ai.response.finish_reasons"] = (response.finish_reason,)
    attributes.update({
        name: value for name, value in response.usage.opentelemetry_attributes().items() if name in _USAGE_ATTRIBUTES
    })
    return attributes


def native_messages(messages: list[dict[str, Any]]) -> str:
    """Project messages to bounded GenAI JSON without cutting a JSON value."""
    masked = mask(messages)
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


def _bounded_json(value: Any, fallback: Any) -> str:
    encoded = _masked_json(value)
    return (encoded if len(encoded) <= _NATIVE_ATTRIBUTE_BYTES else _masked_json(fallback)).decode("utf-8")


def _masked_json(value: Any) -> bytes:
    return _json_bytes(mask(value))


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
