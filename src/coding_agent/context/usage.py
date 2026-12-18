"""Measure the next input, calibrating the unchanged prefix against provider usage."""

import json
from dataclasses import dataclass
from typing import Any

from pydantic_ai.messages import ModelResponse, SystemPromptPart, ToolReturnPart

from . import PreparedRequest
from .limits import ModelLimits


def count_tokens(text: str) -> int:
    # This fallback is offline and accounts for multibyte text. It is not a tokenizer.
    return (len(text.encode("utf-8", errors="replace")) + 2) // 3


def _encoded(value: object) -> int:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    return count_tokens(value)


def _parts(message: Any, counts: dict[str, int]) -> None:
    for part in message.parts:
        category = "conversation"
        if isinstance(part, SystemPromptPart):
            category = "instructions"
        elif isinstance(part, ToolReturnPart):
            category = "tool_results"
        counts[category] += 4 + _encoded(getattr(part, "content", "")) + _encoded(getattr(part, "tool_name", ""))
        if hasattr(part, "tool_call_id"):
            counts[category] += _encoded(part.tool_call_id)
        if hasattr(part, "args"):
            counts[category] += _encoded(part.args)


def _allocate(counts: dict[str, int], total: int) -> dict[str, int]:
    """Provider usage measures the total. Preserve relative estimates for its breakdown."""
    size = sum(counts.values())
    if not size:
        return counts
    scaled = {key: count * total // size for key, count in counts.items()}
    scaled[max(counts, key=counts.get)] += total - sum(scaled.values())
    return scaled


@dataclass
class TokenMeter:
    limits: ModelLimits
    _prefix: PreparedRequest | None = None
    _counts: dict[str, int] | None = None
    _estimated: bool = True

    def reset(self) -> None:
        self._prefix = None
        self._counts = None

    def snapshot(self, request: PreparedRequest) -> dict[str, Any]:
        prefix = self._prefix
        start = 0
        estimated = True
        if (prefix and self._counts and prefix.tools == request.tools
                and prefix.sections == request.sections
                and len(request.messages) >= len(prefix.messages)
                and all(old is new for old, new in zip(prefix.messages[1:], request.messages[1:]))):
            start = len(prefix.messages)
            counts = self._counts.copy()
            estimated = self._estimated or start != len(request.messages)
        else:
            counts = dict(instructions=0, memory=0, skills=0, tools=0, conversation=0, tool_results=0)
            for tool in request.tools:
                counts["tools"] += 6 + _encoded(tool.name) + _encoded(tool.description or "") + _encoded(tool.parameters_json_schema)
        for message in request.messages[start:]:
            _parts(message, counts)
        if start == 0:
            for category, section in request.sections:
                size = count_tokens(section) + 4
                counts["instructions"] -= size
                counts[category] += size
        return {
            "type": "context", "used": sum(counts.values()), "breakdown": counts,
            "model": self.limits.model, "capacity": self.limits.capacity,
            "reserved": self.limits.reserved, "input_limit": self.limits.input_limit,
            "estimated": estimated,
        }

    def observe(self, request: PreparedRequest, response: ModelResponse) -> None:
        usage = response.usage
        if not usage.input_tokens:
            return
        # input_tokens already includes cached input. Only the new response is extra.
        counts = _allocate(self.snapshot(request)["breakdown"], usage.input_tokens)
        if usage.output_tokens:
            counts["conversation"] += usage.output_tokens
        else:
            _parts(response, counts)
        self._estimated = not usage.output_tokens
        self._counts = counts
        self._prefix = PreparedRequest([*request.messages, response], request.tools, request.sections)
