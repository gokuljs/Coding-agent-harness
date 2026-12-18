"""Shorten older tool output without changing tool calls or result ordering."""

from dataclasses import replace

from pydantic_ai.messages import ModelMessage, ToolReturnPart

from .maintenance import excerpt


def trim_results(history: list[ModelMessage]) -> list[ModelMessage]:
    recent = 0
    reads = set()
    updated = list(history)
    for index in range(len(history) - 1, 0, -1):
        message = history[index]
        parts = list(message.parts)
        for i in range(len(parts) - 1, -1, -1):
            part = parts[i]
            if not isinstance(part, ToolReturnPart) or not isinstance(part.content, str):
                continue
            recent += 1
            value = part.content
            duplicate = part.tool_name == "read" and value in reads
            if part.tool_name == "read":
                reads.add(value)
            if part.outcome != "success":
                continue
            if duplicate and len(value) > 96:
                value = "[Identical read output retained in a later result.]"
            elif recent > 2 and len(value.encode("utf-8")) > 1536:
                value = excerpt(value, 1024)
            else:
                continue
            parts[i] = replace(part, content=value)
        if any(a is not b for a, b in zip(parts, message.parts)):
            updated[index] = replace(message, parts=parts)
    return updated


def threshold(used: int, limit: int | None) -> str | None:
    if limit is not None:
        if used * 100 >= limit * 80:
            return "compact"
        if used * 100 >= limit * 60:
            return "microcompact"
    return None
