"""Classify explicit provider size rejections and build a smaller retry in isolation."""

import re
from dataclasses import replace

from pydantic_ai.exceptions import ModelContextWindowExceededError, ModelHTTPError
from pydantic_ai.messages import ModelMessage, TextPart, ToolReturnPart, UserPromptPart

from .maintenance import excerpt


class RecordedOverflow(Exception):
    """Replay the original decision without a deployment or private project context."""

    def __init__(self, retry: bool):
        self.retry = retry


def overflow(error: BaseException) -> bool:
    if isinstance(error, (ModelContextWindowExceededError, RecordedOverflow)):
        return True
    if not isinstance(error, ModelHTTPError) or error.status_code not in (400, 413, 422):
        return False
    body = error.body
    if isinstance(body, dict):
        body = body.get("error", body)
    if isinstance(body, dict):
        if any(body.get(key) in ("context_length_exceeded", "context_window_exceeded", "prompt_too_long")
               for key in ("code", "type")):
            return True
        body = body.get("message")
    return isinstance(body, str) and bool(re.search(
        r"maximum context length|exceeds? (?:the )?(?:model.s )?context (?:window|length)|"
        r"prompt is too long|input (?:tokens? )?exceeds? (?:the )?maximum (?:number of )?tokens?",
        body, re.IGNORECASE,
    ))


def shorten(history: list[ModelMessage]) -> list[ModelMessage]:
    """Keep the task, permissions and every tool pair intact, even on the retry."""
    result = list(history)
    latest = next((i for i in reversed(range(len(history)))
                   if any(isinstance(p, UserPromptPart) for p in history[i].parts)), 0)
    for i, message in enumerate(history[1:], 1):
        parts = list(message.parts)
        for j, part in enumerate(parts):
            if isinstance(part, (ToolReturnPart, TextPart)) or (i < latest and isinstance(part, UserPromptPart)):
                if isinstance(part.content, str) and len(part.content.encode("utf-8")) > 768:
                    parts[j] = replace(part, content=excerpt(part.content, 512))
        if parts != message.parts:
            result[i] = replace(message, parts=parts)
    return result
