from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.tools import ToolDefinition

from coding_agent.agent import AgentSession
from coding_agent.recording import Recording, load_recording
from coding_agent.replay import ReplayDivergence, main, replay
from coding_agent.tools import WorkspaceTools


class _ControlledModel:
    def __init__(self) -> None:
        self.requests: asyncio.Queue[list[ModelMessage]] = asyncio.Queue()
        self.responses: asyncio.Queue[ModelResponse] = asyncio.Queue()

    async def request(self, messages: list[ModelMessage], tools: list[ToolDefinition]) -> ModelResponse:
        self.requests.put_nowait(messages)
        return await self.responses.get()

    async def wait_for_request(self) -> None:
        await asyncio.wait_for(self.requests.get(), 2)


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        workspace = Path(temp.name) / "workspace"
        workspace.mkdir()
        self.note = workspace / "note.txt"
        self.note.write_bytes(b"Original\n")
        self.recording = Recording(Path(temp.name) / "recordings", self.fail)
        self.model = _ControlledModel()
        self.output: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.session = AgentSession(
            self.model, WorkspaceTools(workspace), self.output.put_nowait, observe=self.recording.observe,
        )
        self.addCleanup(self.recording.close)
        self.addAsyncCleanup(self._close_session)
        self.closed = False

    async def _close_session(self) -> None:
        if not self.closed:
            self.closed = True
            await self.session.close()

    async def _events(self) -> list[dict[str, Any]]:
        await self._close_session()
        self.recording.close()
        _, events = load_recording(self.recording.path)
        return events

    async def _wait_for(self, kind: str, **fields: Any) -> dict[str, Any]:
        async with asyncio.timeout(2):
            while True:
                event = await self.output.get()
                if event["type"] == kind and all(event.get(name) == value for name, value in fields.items()):
                    return event

    def _propose_edit(self) -> None:
        self.model.responses.put_nowait(ModelResponse(parts=[ToolCallPart(
            "edit", {"path": "note.txt", "old_text": "Original", "new_text": "Replacement"},
            tool_call_id="edit-1",
        )]))


    async def test_private_interactions_replay_without_preview_or_model_payloads(self):
        from unittest.mock import Mock

        trace = Mock()
        self.session._telemetry = trace
        self.session._private = True
        sentinel = "unique-private-project-detail"
        await self.session.handle({"type": "prompt", "text": sentinel})
        self.model.responses.put_nowait(ModelResponse(parts=[ToolCallPart(
            "edit", {"path": "note.txt", "old_text": "Original", "new_text": sentinel},
            tool_call_id="edit-1",
        )], provider_details={"text": sentinel}))
        approval = await self._wait_for("approval_required")
        self.assertIn(sentinel, approval["details"])
        await self.session.handle({"type": "approval", "approval_id": approval["approval_id"], "approved": False})
        self.model.responses.put_nowait(ModelResponse(parts=[TextPart(sentinel)]))
        await self._wait_for("status", phase="idle")
        events = await self._events()
        self.assertNotIn(sentinel, self.recording.path.read_text())
        self.assertNotIn(sentinel, str(trace.mock_calls))
        await replay(events)

    async def test_command_replays_status_without_recording_output(self):
        await self.session.handle({"type": "prompt", "text": "check"})
        self.model.responses.put_nowait(ModelResponse(parts=[ToolCallPart(
            "bash", {"command": "printf secret-canary; exit 3"}, tool_call_id="b1",
        )]))
        approval = await self._wait_for("approval_required")
        await self.session.handle({"type": "approval", "approval_id": approval["approval_id"], "approved": True})
        self.model.responses.put_nowait(ModelResponse(parts=[TextPart("Failed.")]))
        await self._wait_for("status", phase="idle")
        events = await self._events()
        data = next(e["data"] for e in events if e["kind"] == "tool_executed")
        self.assertEqual(data["command"]["exit_code"], 3)
        self.assertNotIn("secret-canary", self.recording.path.read_text())
        with patch("asyncio.create_subprocess_exec", side_effect=AssertionError):
            await replay(events)

    async def test_denial_replays_without_workspace_and_model(self) -> None:
        await self.session.handle({"type": "prompt", "text": "Edit the fixture. " * 500})
        self._propose_edit()
        approval = await self._wait_for("approval_required")
        await self.session.handle({"type": "approval", "approval_id": approval["approval_id"], "approved": False})
        self.model.responses.put_nowait(ModelResponse(parts=[TextPart("The edit was denied.")]))
        await self._wait_for("status", phase="idle")
        events = await self._events()

        def unexpected_access(*args: Any, **kwargs: Any) -> None:
            self.fail("Offline replay must not access the live workspace or model")

        with (
            patch.object(WorkspaceTools, "__init__", side_effect=unexpected_access),
            patch.object(_ControlledModel, "request", side_effect=unexpected_access),
        ):
            await replay(events)
        self.assertEqual(self.note.read_bytes(), b"Original\n")

        request = next(event for event in events if event["kind"] == "model_request")
        request["data"]["messages"][0]["parts"][0]["content"] = "A different system prompt"
        with self.assertRaisesRegex(ReplayDivergence, rf"Step {request['sequence']} \(model_request\).*content"):
            await replay(events)

    async def test_steering_and_queued_prompt_replay_before_interrupted_model(self) -> None:
        await self.session.handle({"type": "prompt", "text": "Edit the fixture."})
        await self.model.wait_for_request()
        await self.session.handle({"type": "prompt", "text": "Second prompt."})
        await self.session.handle({"type": "steer", "text": "Explain the change instead."})
        self._propose_edit()
        await self.model.wait_for_request()
        self.model.responses.put_nowait(ModelResponse(parts=[TextPart("Here is the explanation.")]))
        await self.model.wait_for_request()
        events = await self._events()

        self.assertTrue(any(
            event["kind"] == "tool_outcome" and event["data"]["outcome"] == "interrupted"
            for event in events
        ))
        await replay(events)

        extra = {"sequence": len(events) + 1, "kind": "input", "time_ns": 0,
                 "data": {"message": {"type": "prompt", "text": "Extra after closing"}}}
        with self.assertRaisesRegex(ReplayDivergence, rf"Step {extra['sequence']} \(input\)"):
            await replay([*events, extra])

    def test_cli_rejects_incomplete_cassette(self) -> None:
        with patch("sys.stderr") as stderr:
            self.assertEqual(main([str(self.recording.path.with_suffix(".partial"))]), 1)
        self.assertIn("incomplete", stderr.write.call_args_list[0].args[0])
