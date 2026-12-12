"""Run the production worker with a scripted model for tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.tools import ToolDefinition

from coding_agent import worker


class ScriptedModel:
    """Make reproducible tool proposals for worker tests."""

    def __init__(self, workspace: Path) -> None:
        self._release = workspace / "release-model"

    async def request(
        self, messages: list[ModelMessage], tools: list[ToolDefinition]
    ) -> ModelResponse:
        request = messages[-1]
        assert isinstance(request, ModelRequest)
        part = request.parts[-1]

        if isinstance(part, ToolReturnPart):
            return ModelResponse([TextPart(f"Test {part.outcome}: {part.content}")])

        assert isinstance(part, UserPromptPart) and isinstance(part.content, str)
        text = part.content
        if text == "Edit after the model gate":
            while not self._release.exists():
                await asyncio.sleep(0.01)
            return ModelResponse([
                TextPart("I will edit the note."),
                ToolCallPart("edit", {"path": "note.txt", "old_text": "Original", "new_text": "Replacement"}),
            ])

        if text == "wait":
            await asyncio.sleep(1)
            return ModelResponse([TextPart("Test wait finished.")])

        command, _, rest = text.partition(" ")
        path, _, content = rest.partition(" ")
        if command == "read" and rest:
            return ModelResponse([ToolCallPart("read", {"path": rest})])
        if command == "write" and path and content:
            return ModelResponse([ToolCallPart("write", {"path": path, "content": content + "\n"})])
        if command == "edit" and path:
            old_text, separator, new_text = content.partition(" => ")
            if old_text and separator:
                return ModelResponse([ToolCallPart(
                    "edit", {"path": path, "old_text": old_text, "new_text": new_text}
                )])
        return ModelResponse([TextPart(f"Test: {text}")])



if __name__ == "__main__":
    with patch.object(worker, "configured_model", return_value=ScriptedModel(Path.cwd())):
        raise SystemExit(worker.main())
