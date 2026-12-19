from __future__ import annotations

import asyncio
import unittest
from unittest.mock import Mock, call, patch
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.tools import ToolDefinition

from coding_agent.agent import AgentSession, AgentTelemetry


class FakeModel:
    def __init__(self) -> None:
        self.requests: asyncio.Queue[list[ModelMessage]] = asyncio.Queue()
        self.responses: asyncio.Queue[ModelResponse | Exception] = asyncio.Queue()

    async def request(
        self, messages: list[ModelMessage], tools: list[ToolDefinition]
    ) -> ModelResponse:
        self.requests.put_nowait(messages)
        response = await self.responses.get()
        if isinstance(response, Exception):
            raise response
        return response


@dataclass
class FakePreparedTool:
    approval: str | None
    run: Callable[[], Awaitable[str]]

    async def execute(self) -> str:
        return await self.run()


class FakeTools:
    def __init__(self) -> None:
        self.definitions = [ToolDefinition(name=name) for name in ("read", "edit", "bash")]
        self.prepared: list[str] = []
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.results: asyncio.Queue[str | Exception] = asyncio.Queue()

    async def prepare(self, name: str, arguments: dict[str, Any]) -> FakePreparedTool:
        self.prepared.append(name)

        async def run() -> str:
            self.started.put_nowait(name)
            result = await self.results.get()
            if isinstance(result, Exception):
                raise result
            return result

        approval = None if name == "read" else f"Allow {name}?"
        return FakePreparedTool(approval, run)


def user_prompts(messages: list[ModelMessage]) -> list[str]:
    return [
        part.content
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, UserPromptPart) and isinstance(part.content, str)
    ]


def tool_results(messages: list[ModelMessage]) -> list[ToolReturnPart]:
    return [
        part
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.model = FakeModel()
        self.tools = FakeTools()
        self.events: list[dict[str, Any]] = []
        self.event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.telemetry = Mock(spec=AgentTelemetry)
        self.recording: list[tuple[str, dict[str, Any]]] = []
        self.session = AgentSession(
            self.model, self.tools, self.capture_event,
            observe=lambda kind, data: self.recording.append((kind, data)), telemetry=self.telemetry,
        )
        self.addAsyncCleanup(self.session.close)

    def capture_event(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        self.event_queue.put_nowait(event)

    async def event(self, event_type: str, **fields: Any) -> dict[str, Any]:
        async with asyncio.timeout(2):
            while True:
                event = await self.event_queue.get()
                if event["type"] == event_type and all(
                    event.get(key) == value for key, value in fields.items()
                ):
                    return event

    async def send(self, text: str, kind: str = "prompt") -> None:
        await self.session.handle({"type": kind, "text": text})

    async def request(self) -> list[ModelMessage]:
        return await asyncio.wait_for(self.model.requests.get(), 2)

    def respond(self, *parts: TextPart | ToolCallPart) -> ModelResponse:
        response = ModelResponse(list(parts))
        self.model.responses.put_nowait(response)
        return response

    async def approve(self, approval_id: str, approved: bool) -> None:
        await self.session.handle(
            {"type": "approval", "approval_id": approval_id, "approved": approved}
        )

    async def test_command_failure_preserves_exit_status_without_a_tool_exception(self) -> None:
        from coding_agent.tools import CommandResult, _ProcessOutput

        await self.send("check")
        await self.request()
        self.respond(ToolCallPart("bash", {"command": "exit 3"}, tool_call_id="b1"))
        approval = await self.event("approval_required")
        await self.approve(approval["approval_id"], True)
        self.tools.results.put_nowait(CommandResult("Exit code 3", _ProcessOutput("", 3, False, False)))
        result, = tool_results(await self.request())
        self.assertEqual((result.outcome, result.content), ("failed", "Exit code 3"))
        self.assertFalse(any(e["type"] == "error" for e in self.events))
        self.respond(TextPart("Command failed"))
        await self.event("status", phase="idle")

    async def test_patch_only_applies_after_explicit_approval(self) -> None:
        applied = asyncio.Event()

        class Patch:
            preview = "--- a/note.txt\n+++ b/note.txt\n-Old\n+New"

            async def apply(self):
                applied.set()

        async def review():
            return Patch()

        self.session = AgentSession(self.model, self.tools, self.capture_event, review_patch=review)
        self.addAsyncCleanup(self.session.close)
        await self.session.handle({"type": "apply_patch"})
        first = await self.event("approval_required", name="apply_patch")
        self.assertIn("+New", first["details"])
        self.assertFalse(applied.is_set())
        await self.approve(first["approval_id"], False)
        await self.event("status", phase="idle")
        self.assertFalse(applied.is_set())
        await self.session.handle({"type": "apply_patch"})
        second = await self.event("approval_required", name="apply_patch")
        await self.approve(second["approval_id"], True)
        await asyncio.wait_for(applied.wait(), 1)
        await self.event("message", role="assistant", text="Sandbox patch applied locally.")
        self.assertTrue(self.model.requests.empty())

    async def test_expired_remote_approval_cannot_run_the_tool(self) -> None:
        expired = asyncio.Event()

        async def on_expiry():
            expired.set()

        self.session = AgentSession(
            self.model, self.tools, self.capture_event,
            approval_timeout=0.01, on_approval_expired=on_expiry,
        )
        self.addAsyncCleanup(self.session.close)
        await self.send("Edit a file")
        await self.request()
        self.respond(ToolCallPart("edit", {}, tool_call_id="edit-1"))
        approval = await self.event("approval_required", name="edit")
        await asyncio.wait_for(expired.wait(), 1)
        await self.approve(approval["approval_id"], True)
        self.assertTrue(self.tools.started.empty())
        self.assertIn("Approval expired", tool_results(await self.request())[0].content)

    async def test_timing_pairs_model_approval_tool_and_interrupted_model_stages(self) -> None:
        now = 0
        with patch("coding_agent.agent.monotonic_ns", side_effect=lambda: now):
            await self.send("Edit the file")
            await self.request()
            now += 120_000_000
            self.respond(ToolCallPart("edit", {}, tool_call_id="edit-1"))
            approval = await self.event("approval_required", name="edit")
            now += 3_000_000_000
            await self.approve(approval["approval_id"], True)
            self.assertEqual(await asyncio.wait_for(self.tools.started.get(), 2), "edit")
            now += 45_000_000
            self.tools.results.put_nowait("File updated")
            self.assertEqual(tool_results(await self.request())[0].content, "File updated")
            now += 250_000_000
            await self.session.close()

        self.telemetry.finish_turn.assert_called_once_with("interrupted", None)
        events = [event for event in self.events if event["type"].startswith("stage_")]
        pairs = list(zip(events[::2], events[1::2], strict=True))
        self.assertEqual(
            [
                (start["kind"], start.get("name"), finish["duration_ms"], finish["outcome"])
                for start, finish in pairs
            ],
            [("model", None, 120, "completed"), ("approval", "edit", 3000, "approved"),
             ("tool", "edit", 45, "completed"), ("model", None, 250, "interrupted")],
        )
        self.assertEqual(len({start["stage_id"] for start, _ in pairs}), 4)
        for start, finish in pairs:
            self.assertEqual((start["type"], finish["type"]), ("stage_started", "stage_finished"))
            self.assertEqual(start["stage_id"], finish["stage_id"])

    async def test_prompts_wait_for_the_whole_active_run_in_order(self) -> None:
        await self.send("Read the source")
        self.assertEqual(user_prompts(await self.request()), ["Read the source"])
        await self.send("First follow-up")
        await self.event("queued", kind="prompt", count=1)
        self.respond(ToolCallPart("read", {"path": "source.py"}, tool_call_id="read-1"))
        self.assertEqual(await asyncio.wait_for(self.tools.started.get(), 2), "read")

        await self.send("Second follow-up")
        await self.event("queued", kind="prompt", count=2)
        self.assertTrue(self.model.requests.empty())
        self.telemetry.start_turn.assert_called_once_with("Read the source")
        self.tools.results.put_nowait("source.py contents")
        continuation = await self.request()
        self.assertEqual(user_prompts(continuation), ["Read the source"])
        self.assertEqual(tool_results(continuation)[0].content, "source.py contents")
        original_answer = self.respond(TextPart("I read the source."))

        first_follow_up = await self.request()
        self.assertIn(original_answer, first_follow_up)
        self.assertEqual(user_prompts(first_follow_up), ["Read the source", "First follow-up"])
        self.respond(TextPart("First follow-up answer."))
        self.assertEqual(
            user_prompts(await self.request()),
            ["Read the source", "First follow-up", "Second follow-up"],
        )
        self.respond(TextPart("Second follow-up answer."))
        await self.event("status", phase="idle")

    async def test_steering_waits_for_model_and_skips_its_tools(self) -> None:
        await self.send("Edit the file and run tests")
        await self.request()
        await self.send("Next task")
        await self.event("queued", kind="prompt", count=1)
        await self.send("Explain it only", kind="steer")
        await self.event("queued", kind="steer", count=1)
        await self.send("Keep it short", kind="steer")
        await self.event("queued", kind="steer", count=2)
        self.assertTrue(self.model.requests.empty())

        old_response = self.respond(
            TextPart("I'll make the change."),
            ToolCallPart("edit", {}, tool_call_id="edit-1"),
            ToolCallPart("bash", {}, tool_call_id="bash-1"),
        )
        steered = await self.request()
        self.assertIn(old_response, steered)
        self.assertEqual(self.tools.prepared, [])
        self.assertEqual(
            user_prompts(steered),
            ["Edit the file and run tests", "Explain it only", "Keep it short"],
        )
        self.assertEqual(
            [(result.tool_call_id, result.outcome) for result in tool_results(steered)],
            [("edit-1", "interrupted"), ("bash-1", "interrupted")],
        )
        self.assertEqual(
            [event["text"] for event in self.events if event["type"] == "steering_applied"],
            ["Explain it only", "Keep it short"],
        )
        self.assertFalse(any(event.get("text") == "I'll make the change." for event in self.events))

        self.respond(TextPart("Here is the explanation."))
        self.assertEqual(user_prompts(await self.request())[-1], "Next task")
        self.respond(TextPart("Answer to next task."))
        await self.event("status", phase="idle")
        self.assertEqual(self.telemetry.start_turn.call_args_list, [
            call("Edit the file and run tests"), call("Next task"),
        ])
        self.assertEqual(self.telemetry.finish_turn.call_args_list, [call("completed", None)] * 2)

    async def test_steering_continues_after_a_potential_final_answer(self) -> None:
        await self.send("Explain the module")
        await self.request()
        await self.send("Explain just its public interface", kind="steer")
        self.respond(TextPart("Old final answer."))

        self.assertEqual(user_prompts(await self.request())[-1], "Explain just its public interface")
        self.respond(TextPart("Revised final answer."))
        await self.event("message", role="assistant", text="Revised final answer.")
        await self.event("status", phase="idle")
        self.assertFalse(any(event.get("text") == "Old final answer." for event in self.events))

    async def test_approvals_are_required_and_match_the_pending_action(self) -> None:
        await self.send("Edit the file and run tests")
        await self.request()
        self.respond(
            ToolCallPart("edit", {}, tool_call_id="edit-1"),
            ToolCallPart("bash", {}, tool_call_id="bash-1"),
        )
        edit = await self.event("approval_required", name="edit")
        await self.approve("unrelated", True)
        await self.event("error", message="This approval is no longer pending.")
        self.assertTrue(self.tools.started.empty())
        await self.approve(edit["approval_id"], False)

        bash = await self.event("approval_required", name="bash")
        await self.approve(edit["approval_id"], True)
        await self.event("error", message="This approval is no longer pending.")
        self.assertTrue(self.tools.started.empty())
        await self.approve(bash["approval_id"], True)
        self.assertEqual(await asyncio.wait_for(self.tools.started.get(), 2), "bash")
        self.tools.results.put_nowait("All tests passed")

        results = tool_results(await self.request())
        self.assertEqual(
            [(result.tool_call_id, result.outcome) for result in results],
            [("edit-1", "denied"), ("bash-1", "success")],
        )
        self.assertEqual(results[1].content, "All tests passed")
        self.assertTrue(self.tools.started.empty())
        self.respond(TextPart("Finished."))
        await self.event("status", phase="idle")
        decision = {"name": "edit", "decision": "denied"}
        self.telemetry.observe.assert_any_call("approval_decision", decision, tool_call_id="edit-1")
        self.assertIn(("approval_decision", decision), self.recording)
        self.telemetry.finish_turn.assert_called_once_with("completed", None)

    async def test_steering_closes_pending_approval_before_mutation(self) -> None:
        await self.send("Edit the file")
        await self.request()
        self.respond(ToolCallPart("edit", {}, tool_call_id="edit-1"))
        approval = await self.event("approval_required", name="edit")
        await self.send("Leave the file alone", kind="steer")
        await self.event("approval_resolved", approval_id=approval["approval_id"])

        continuation = await self.request()
        self.assertEqual(tool_results(continuation)[0].outcome, "interrupted")
        self.assertEqual(user_prompts(continuation)[-1], "Leave the file alone")
        self.assertTrue(self.tools.started.empty())
        self.respond(TextPart("The file is unchanged."))
        await self.event("status", phase="idle")
        stages = [event["kind"] for event in self.events if event["type"] == "stage_started"]
        outcomes = [event["outcome"] for event in self.events if event["type"] == "stage_finished"]
        self.assertEqual(stages, ["model", "approval", "model"])
        self.assertEqual(outcomes, ["completed", "interrupted", "completed"])

    async def test_approval_received_before_steering_still_runs_once(self) -> None:
        await self.send("Edit then run tests")
        await self.request()
        self.respond(
            ToolCallPart("edit", {}, tool_call_id="edit-1"),
            ToolCallPart("bash", {}, tool_call_id="bash-1"),
        )
        approval = await self.event("approval_required", name="edit")
        self.tools.results.put_nowait("File changed")
        await self.approve(approval["approval_id"], True)
        await self.send("Explain the edit without running tests", kind="steer")

        continuation = await self.request()
        self.assertEqual(
            [(item.tool_call_id, item.outcome) for item in tool_results(continuation)],
            [("edit-1", "success"), ("bash-1", "interrupted")],
        )
        self.assertEqual(self.tools.prepared, ["edit"])
        self.assertEqual(self.tools.started.get_nowait(), "edit")
        self.assertTrue(self.tools.started.empty())
        self.assertEqual(user_prompts(continuation)[-1], "Explain the edit without running tests")
        self.respond(TextPart("I changed the file."))
        await self.event("status", phase="idle")

    async def test_steering_lets_a_started_tool_finish(self) -> None:
        await self.send("Read then edit the source")
        await self.request()
        self.respond(
            ToolCallPart("read", {}, tool_call_id="read-1"),
            ToolCallPart("edit", {}, tool_call_id="edit-1"),
        )
        self.assertEqual(await asyncio.wait_for(self.tools.started.get(), 2), "read")
        await self.send("Summarize it instead", kind="steer")
        self.assertTrue(self.model.requests.empty())
        self.tools.results.put_nowait("source.py contents")

        continuation = await self.request()
        self.assertEqual(user_prompts(continuation)[-1], "Summarize it instead")
        self.assertEqual(self.tools.prepared, ["read"])
        self.assertEqual(
            [result.outcome for result in tool_results(continuation)],
            ["success", "interrupted"],
        )
        self.respond(TextPart("Summary."))
        await self.event("status", phase="idle")

    async def test_a_provider_error_keeps_the_next_prompt_runnable(self) -> None:
        await self.send("First task")
        await self.request()
        await self.send("Second task")
        self.model.responses.put_nowait(RuntimeError("private provider details"))
        await self.event("error", message="The run failed (RuntimeError).")
        self.assertEqual(user_prompts(await self.request())[-1], "Second task")
        self.respond(TextPart("Task done."))
        await self.event("status", phase="idle")
        self.assertFalse(any("private provider details" in str(event) for event in self.events))
        outcomes = [event["outcome"] for event in self.events if event["type"] == "stage_finished"]
        self.assertEqual(outcomes, ["failed", "completed"])
        self.assertEqual(self.telemetry.finish_turn.call_args_list, [
            call("failed", "RuntimeError"), call("completed", None),
        ])

    async def test_recovered_tool_failure_leaves_the_turn_completed(self) -> None:
        await self.send("Read the file")
        await self.request()
        self.respond(ToolCallPart("read", {}, tool_call_id="read-1"))
        self.assertEqual(await asyncio.wait_for(self.tools.started.get(), 2), "read")
        self.tools.results.put_nowait(OSError("File disappeared"))
        results = tool_results(await self.request())
        self.assertEqual([result.outcome for result in results], ["failed"])
        self.respond(TextPart("The file is unavailable."))
        await self.event("message", role="assistant", text="The file is unavailable.")
        await self.event("status", phase="idle")

        self.telemetry.observe.assert_any_call(
            "tool_outcome", {"name": "read", "outcome": "failed", "content": "Tool error: File disappeared"},
            tool_call_id="read-1",
        )
        self.telemetry.finish_turn.assert_called_once_with("completed", None)

    async def test_close_interrupts_the_running_tool_without_starting_a_queued_prompt(self) -> None:
        await self.send("Read the file")
        await self.request()
        self.respond(ToolCallPart("read", {}, tool_call_id="read-1"))
        self.assertEqual(await asyncio.wait_for(self.tools.started.get(), 2), "read")
        await self.send("Run next")
        await self.session.close()

        self.telemetry.start_turn.assert_called_once_with("Read the file")
        self.telemetry.observe.assert_any_call(
            "tool_outcome", {"name": "read", "outcome": "interrupted", "content": "The session closed."},
            tool_call_id="read-1",
        )
        self.telemetry.finish_turn.assert_called_once_with("interrupted", None)

    async def test_close_interrupts_an_approval_without_a_decision(self) -> None:
        await self.send("Edit the file")
        await self.request()
        self.respond(ToolCallPart("edit", {}, tool_call_id="edit-1"))
        await self.event("approval_required", name="edit")
        await self.session.close()

        self.assertTrue(self.tools.started.empty())
        self.assertNotIn("approval_decision", [kind for kind, _ in self.recording])
        self.telemetry.observe.assert_any_call(
            "tool_outcome", {"name": "edit", "outcome": "interrupted", "content": "The session closed."},
            tool_call_id="edit-1",
        )
        self.telemetry.finish_turn.assert_called_once_with("interrupted", None)

    async def test_empty_response_and_call_limit_end_their_turns_as_failures(self) -> None:
        self.session = AgentSession(
            self.model, self.tools, self.capture_event, max_model_calls=1, telemetry=self.telemetry,
        )
        self.addAsyncCleanup(self.session.close)
        await self.send("Empty response")
        await self.request()
        self.respond()
        await self.event("status", phase="idle")

        await self.send("Call limit")
        await self.request()
        self.respond(ToolCallPart("edit", {}, tool_call_id="skipped-1"))
        await self.event("status", phase="idle")
        self.assertEqual(self.telemetry.finish_turn.call_args_list, [
            call("failed", "EmptyModelResponse"), call("failed", "ModelCallLimitReached"),
        ])
        self.assertEqual(self.tools.prepared, [])

    async def test_telemetry_failure_warns_once_without_changing_the_recording(self) -> None:
        self.telemetry.start_turn.side_effect = RuntimeError("private telemetry details")
        for prompt in ("First task", "Second task"):
            await self.send(prompt)
            await self.request()
            self.respond(TextPart("Task done."))
            await self.event("status", phase="idle")

        self.telemetry.start_turn.assert_called_once_with("First task")
        self.telemetry.finish_turn.assert_not_called()
        self.assertEqual([event["type"] for event in self.events].count("warning"), 1)
        self.assertNotIn("private telemetry details", str(self.events))
        self.assertEqual([kind for kind, _ in self.recording].count("model_response"), 2)
        self.assertFalse(any(data.get("event", {}).get("type") == "warning" for _, data in self.recording))
