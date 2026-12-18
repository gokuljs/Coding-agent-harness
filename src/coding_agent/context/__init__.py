"""Assemble the input for a single model call without changing the conversation."""

from dataclasses import dataclass, replace

from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart
from pydantic_ai.tools import ToolDefinition


@dataclass
class PreparedRequest:
    messages: list[ModelMessage]
    tools: list[ToolDefinition]


def prepare_request(
    history: list[ModelMessage], tools: list[ToolDefinition], *, sections: tuple[str, ...] = ()
) -> PreparedRequest:
    messages = list(history)
    additions = [SystemPromptPart(text) for text in sections if text]
    if additions:
        first = messages[0]
        if not isinstance(first, ModelRequest):
            raise ValueError("The conversation must start with system instructions.")
        messages[0] = replace(first, parts=[*first.parts, *additions])
    return PreparedRequest(messages, list(tools))
