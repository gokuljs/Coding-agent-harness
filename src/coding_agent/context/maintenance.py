"""Bound private extracts independently of the agent's tool-enabled request."""

from collections.abc import Awaitable, Callable
from typing import Protocol

from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.tools import ToolDefinition

from ..memory.corrections import temporary
from . import PreparedRequest, prepare_request
from .usage import TokenMeter


class ModelClient(Protocol):
    async def request(
        self, messages: list[ModelMessage], tools: list[ToolDefinition]
    ) -> ModelResponse: ...


def excerpt(text: str, byte_limit: int) -> str:
    data = text.encode("utf-8", errors="replace")
    if len(data) <= byte_limit:
        return text
    marker = "\n[...omitted...]\n"
    size = max(0, byte_limit - len(marker))
    head = size // 3
    return data[:head].decode("utf-8", errors="ignore") + marker + data[len(data) - size + head:].decode(
        "utf-8", errors="ignore"
    )


def transcript(history: list[ModelMessage], meter: TokenMeter, *, memory: bool = False) -> str:
    # Keep the objective and the latest corrections. Tool output is never a memory source.
    lines = []
    for message in history[1:]:
        for part in message.parts:
            if isinstance(part, UserPromptPart):
                text = str(part.content)
                if memory and (temporary(text) or text.startswith("Conversation summary for reference.")):
                    continue
                lines.append(f"User: {text}")
            elif not memory and isinstance(part, TextPart):
                lines.append(f"Assistant: {part.content}")
            elif not memory and isinstance(part, ToolCallPart):
                lines.append(f"Call {part.tool_name}: {excerpt(str(part.args), 1000)}")
            elif not memory and isinstance(part, ToolReturnPart):
                lines.append(f"Result {part.tool_name} ({part.outcome}): {excerpt(str(part.content), 1500)}")
    budget = meter.limits.input_limit or 8192
    return excerpt("\n".join(lines), min(96000, max(128, (budget - 512) * 3)))


async def generate(
    request_model: Callable[[PreparedRequest], Awaitable[ModelResponse]], meter: TokenMeter, prompt: str,
) -> str:
    request = prepare_request([ModelRequest.user_text_prompt(prompt)], [])
    limit = meter.limits.input_limit
    if limit is not None and TokenMeter(meter.limits).snapshot(request)["used"] > limit:
        raise ValueError("The context operation exceeds the model input limit.")
    response = await request_model(request)
    if response.finish_reason in ("length", "error", "content_filter") or any(
        isinstance(part, ToolCallPart) for part in response.parts
    ):
        raise ValueError("Incomplete context response.")
    text = "\n".join(part.content for part in response.parts if isinstance(part, TextPart)).strip()
    if not text:
        raise ValueError("Empty context response.")
    return text
