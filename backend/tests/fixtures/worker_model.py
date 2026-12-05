"""Start a real worker whose first proposed edit can be held by the test."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.tools import ToolDefinition

from coding_agent.tools import WorkspaceTools
from coding_agent.worker import _DemoModel, _serve


class GatedModel(_DemoModel):
    def __init__(self, workspace: Path) -> None:
        self._release = workspace / "release-model"

    async def request(
        self, messages: list[ModelMessage], tools: list[ToolDefinition]
    ) -> ModelResponse:
        request = messages[-1]
        if isinstance(request, ModelRequest):
            part = request.parts[-1]
            if isinstance(part, UserPromptPart) and part.content == "Edit after the model gate":
                while not self._release.exists():
                    await asyncio.sleep(0.01)
                return ModelResponse([
                    TextPart("I will edit the note."),
                    ToolCallPart("edit", {"path": "note.txt", "old_text": "Original", "new_text": "Replacement"}),
                ])
        return await super().request(messages, tools)


if __name__ == "__main__":
    workspace = Path(sys.argv[1])
    raise SystemExit(asyncio.run(_serve(GatedModel(workspace), WorkspaceTools(workspace))))
