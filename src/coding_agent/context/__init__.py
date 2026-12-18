"""Assemble the input for a single model call without changing the conversation."""

from dataclasses import dataclass, replace

from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart
from pydantic_ai.tools import ToolDefinition


@dataclass
class PreparedRequest:
    messages: list[ModelMessage]
    tools: list[ToolDefinition]
    sections: tuple[tuple[str, str], ...] = ()


def prepare_request(
    history: list[ModelMessage], tools: list[ToolDefinition], *, sections: tuple[tuple[str, str], ...] = ()
) -> PreparedRequest:
    messages = list(history)
    sections = tuple((category, text) for category, text in sections if text)
    additions = [SystemPromptPart(text) for _, text in sections]
    if additions:
        first = messages[0]
        if not isinstance(first, ModelRequest):
            raise ValueError("The conversation must start with system instructions.")
        messages[0] = replace(first, parts=[*first.parts, *additions])
    return PreparedRequest(messages, list(tools), sections)
