"""Replay a completed Cipher session without a model provider or workspace tools."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ModelResponse
from pydantic_ai.tools import ToolDefinition

from coding_agent.agent import AgentSession
from coding_agent.context.privacy import PRIVATE, private_event
from coding_agent.context.project import PROJECT_TOOLS
from coding_agent.context.recovery import RecordedOverflow
from coding_agent.feedback.verification import Verdict
from coding_agent.recording import load_recording
from coding_agent.supervisor import _DELEGATE, _REVIEW
from coding_agent.tools import CommandResult, ToolArgumentError, _ProcessOutput, workspace_tool_definitions


_REPLAY_INPUTS = frozenset({"input", "session_close"})
_REQUEST_PARTS_WITH_CLOCKS = frozenset({"system-prompt", "user-prompt", "tool-return"})


class ReplayDivergence(ValueError):
    """The current agent took a different step from the recording."""


def _request_data(data: dict[str, Any]) -> dict[str, Any]:
    # Drop clocks on agent-created messages only. Tool arguments and model-supplied
    # metadata can contain their own significant timestamp fields.
    messages = []
    for message in data["messages"]:
        if message["kind"] == "request":
            message = {key: value for key, value in message.items() if key != "timestamp"}
            message["parts"] = [
                {key: value for key, value in part.items() if key != "timestamp"}
                if part["part_kind"] in _REQUEST_PARTS_WITH_CLOCKS else part
                for part in message["parts"]
            ]
        messages.append(message)
    return {**data, "messages": messages}


def _first_difference(expected: Any, actual: Any, path: str = "data") -> str | None:
    if type(expected) is type(actual):
        if isinstance(expected, dict):
            missing = expected.keys() - actual.keys()
            extra = actual.keys() - expected.keys()
            if missing or extra:
                return f"{path} has missing fields {sorted(missing)!r} and extra fields {sorted(extra)!r}"
            for key in expected:
                difference = _first_difference(expected[key], actual[key], f"{path}.{key}")
                if difference:
                    return difference
            return None
        if isinstance(expected, list):
            if len(expected) != len(actual):
                return f"{path} expected {len(expected)} items, saw {len(actual)}"
            for index, (left, right) in enumerate(zip(expected, actual, strict=True)):
                difference = _first_difference(left, right, f"{path}[{index}]")
                if difference:
                    return difference
            return None
        if expected == actual:
            return None
        if isinstance(expected, str) and max(len(expected), len(actual)) > 160:
            offset = next(
                (index for index, (left, right) in enumerate(zip(expected, actual)) if left != right),
                min(len(expected), len(actual)),
            )
            window = slice(max(0, offset - 40), offset + 40)
            return f"{path} differs at character {offset + 1}: expected {expected[window]!r}, saw {actual[window]!r}"
    return f"{path} expected {expected!r:.160}, saw {actual!r:.160}"


class _Cursor:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events
        self.position = 0
        self.session: AgentSession
        self.changed = asyncio.Event()
        self.failure: ReplayDivergence | None = None
        self.approval_ids: dict[str, str] = {}
        self.live_approval_ids: dict[str, str] = {}
        self.live_stage_ids: dict[str, str] = {}
        self.delegating = False
        self.child_approval: asyncio.Task | None = None
        self.child_steered = False

    @property
    def next(self) -> dict[str, Any] | None:
        return self.events[self.position] if self.position < len(self.events) else None

    def output(self, offset: int = 0) -> dict:
        index = self.position + offset
        if index < len(self.events) and self.events[index]["kind"] == "output":
            event = self.events[index]["data"].get("event")
            if isinstance(event, dict):
                return event
        return {}

    def _advance(self) -> None:
        self.position += 1
        self._notify()

    def _notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()

    def fail(self, reason: str) -> None:
        if self.failure is None:
            event = self.next
            step = event["sequence"] if event else self.position + 1
            expected = event["kind"] if event else "end of tape"
            self.failure = ReplayDivergence(f"Step {step} ({expected}): {reason}")
            self._notify()

    def _map_id(
        self, event: dict[str, Any], expected: dict[str, Any], field: str,
        ids: dict[str, str], *, start: bool,
    ) -> None:
        current_id = event.get(field)
        saved_id = expected.get(field)
        if not isinstance(current_id, str) or not isinstance(saved_id, str):
            return
        if start:
            if current_id in ids or saved_id in ids.values():
                self.fail(f"{field} was used for more than one event")
                return
            ids[current_id] = saved_id
            if field == "approval_id":
                self.approval_ids[saved_id] = current_id
        event[field] = ids.get(current_id, current_id)

    def _output_data(
        self, expected: dict[str, Any], actual: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        saved_event = dict(expected["event"])
        event = dict(actual["event"])
        if event.get("type") == saved_event.get("type"):
            kind = event.get("type")
            if kind in ("stage_started", "stage_finished"):
                self._map_id(event, saved_event, "stage_id", self.live_stage_ids, start=kind == "stage_started")
                if kind == "stage_finished":
                    saved_event.pop("duration_ms", None)
                    event.pop("duration_ms", None)
            elif kind in ("approval_required", "approval_resolved"):
                self._map_id(
                    event, saved_event, "approval_id", self.live_approval_ids, start=kind == "approval_required"
                )
        return {**expected, "event": saved_event}, {**actual, "event": event}

    def observe(self, kind: str, data: dict[str, Any]) -> None:
        if self.failure:
            return
        event = self.next
        if event is None or event["kind"] != kind:
            self.fail(f"saw {kind}")
            return
        expected = event["data"]
        try:
            if expected.get("private"):
                data = private_event(kind, data)
                if kind == "input":
                    # Older cassettes kept the model's raw steering target.
                    expected = private_event(kind, expected)
            if kind == "model_request":
                if change := expected.get("history_change"):
                    # Context commands never run offline. Resume from the recorded
                    # conversation boundary, then compare every subsequent request.
                    if change not in ("clear", "microcompact", "compact", "recovery", "cancel"):
                        raise ValueError("Invalid history change.")
                    if change == "cancel":
                        # Prompt cancellation runs in replay and must restore history itself.
                        if data.get("history_change") != "cancel":
                            raise ValueError("Expected cancellation.")
                    elif change == "clear":
                        data["messages"] = [data["messages"][0], data["messages"][-1]]
                        self.session._history = [self.session._history[0], self.session._history[-1]]
                    else:
                        # A private checkpoint contains a placeholder for the system
                        # prompt. It must never become the next conversation's system.
                        restored = ModelMessagesTypeAdapter.validate_python(expected["messages"][1:])
                        self.session._history = [self.session._history[0], *restored]
                        data["messages"] = [data["messages"][0], *expected["messages"][1:]]
                    data["history_change"] = change
                expected, data = _request_data(expected), _request_data(data)
            elif kind == "output":
                expected, data = self._output_data(expected, data)
            elif kind == "input":
                message = dict(data["message"])
                current_id = message.get("approval_id")
                if message.get("type") == "approval" and isinstance(current_id, str):
                    message["approval_id"] = self.live_approval_ids.get(current_id, current_id)
                data = {**data, "message": message}
            difference = _first_difference(expected, data)
        except (KeyError, TypeError, ValueError):
            self.fail(f"invalid {kind} data")
            return
        if difference:
            self.fail(difference)
        elif not self.failure:
            self._advance()

    def input_message(self, event: dict[str, Any]) -> dict[str, Any]:
        message = dict(event["data"]["message"])
        recorded_id = message.get("approval_id")
        if message.get("type") == "approval" and isinstance(recorded_id, str):
            message["approval_id"] = self.approval_ids.get(recorded_id, recorded_id)
        return message

    async def wait_for_inputs(self) -> None:
        # Summaries and private verification approvals may pause for steering.
        while not self.failure and self.next and self.next["kind"] in _REPLAY_INPUTS:
            await self.changed.wait()

    async def delegate_approvals(self) -> None:
        """Only the root's approval dialogue appears inside a recorded delegate call."""
        self.delegating = True
        try:
            while not self.failure:
                await self.wait_for_inputs()
                stage = self.output()
                if stage.get("type") != "stage_started" or stage.get("kind") != "approval":
                    return
                # _ask emits the stage, status and request without yielding. Re-run
                # that dialogue, validating each event and decision with observe().
                request = self.output(2)
                if (request.get("type") != "approval_required" or not isinstance(stage.get("name"), str)
                        or request.get("name") != stage["name"]):
                    self.fail("invalid delegated approval")
                    raise asyncio.CancelledError
                self.child_approval = asyncio.create_task(self.session._ask(
                    stage["name"], PRIVATE, tool_call_id="", allow_all=request.get("allow_all") is True,
                ))
                try:
                    await self.child_approval
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    # A targeted correction stopped just the child asking for approval.
                finally:
                    self.child_approval = None
                    self.child_steered = False
        finally:
            self.delegating = False

    async def result(self, success: str, failure: str) -> dict[str, Any]:
        while not self.failure:
            event = self.next
            if event is None:
                self.fail(f"the agent requested a recorded {success} after the tape ended")
                break
            kind = event["kind"]
            if kind in _REPLAY_INPUTS:
                await self.changed.wait()
            elif kind == success:
                return event["data"]
            elif kind == failure:
                error = event["data"].get("type")
                message = event["data"].get("message", "")
                if error == "ContextOverflow" and isinstance(event["data"].get("retry"), bool):
                    raise RecordedOverflow(event["data"]["retry"])
                if error == "CancelledError":
                    raise asyncio.CancelledError
                if error == "ToolArgumentError" and isinstance(message, str):
                    raise ToolArgumentError(message)
                if isinstance(error, str) and error.isidentifier() and isinstance(message, str):
                    raise type(error, (Exception,), {})(message)
                self.fail(f"invalid {failure} data")
            else:
                self.fail(f"the agent requested a recorded {success}, saw {kind}")
        # Ordinary exceptions get converted into an agent error or tool return. The
        # driver reports the original mismatch and cancels the session instead.
        raise asyncio.CancelledError


class _ReplayModel:
    def __init__(self, cursor: _Cursor) -> None:
        self.cursor = cursor

    async def request(self, messages: list[ModelMessage], tools: list[ToolDefinition]) -> ModelResponse:
        data = await self.cursor.result("model_response", "model_error")
        try:
            response, = ModelMessagesTypeAdapter.validate_python([data["response"]])
        except (KeyError, ValidationError):
            response = None
        if isinstance(response, ModelResponse):
            return response
        self.cursor.fail("invalid model response data")
        raise asyncio.CancelledError


class _ReplayPreparedTool:
    def __init__(self, cursor: _Cursor, name: str, approval: str | None, auto_eligible: bool) -> None:
        self.cursor = cursor
        self.name = name
        self.approval = approval
        self.auto_eligible = auto_eligible

    async def execute(self) -> str:
        if self.name == _DELEGATE.name:
            await self.cursor.delegate_approvals()
        data = await self.cursor.result("tool_executed", "tool_execute_error")
        result = data.get("result")
        if isinstance(result, str):
            if "command" in data:
                facts = data["command"]
                if (isinstance(facts, dict) and set(facts) == {"exit_code", "duration_ms", "timed_out", "truncated"}
                        and (facts["exit_code"] is None or type(facts["exit_code"]) is int)
                        and type(facts["duration_ms"]) is int and facts["duration_ms"] >= 0
                        and type(facts["timed_out"]) is bool and type(facts["truncated"]) is bool):
                    return CommandResult(result, _ProcessOutput(stdout="", **facts))
                self.cursor.fail("invalid command status")
                raise asyncio.CancelledError
            return result
        self.cursor.fail("invalid recorded tool result")
        raise asyncio.CancelledError


class _ReplayTools:
    def __init__(self, cursor: _Cursor, definitions: list[ToolDefinition]) -> None:
        self.cursor = cursor
        self.base = definitions

    @property
    def definitions(self) -> list[ToolDefinition]:
        # Solo turns and integration review change this list per request. Use
        # real schemas for comparison without installing any live handlers.
        event = self.cursor.next
        if not event or event["kind"] != "model_request":
            return self.base
        names = {tool.get("name") for tool in event["data"].get("tools", [])}
        return self.base + [tool for tool in (_REVIEW, _DELEGATE) if tool.name in names]

    async def prepare(self, name: str, arguments: dict[str, Any]) -> _ReplayPreparedTool:
        data = await self.cursor.result("tool_prepared", "tool_prepare_error")
        approval = data.get("approval")
        eligible = data.get("auto_eligible", False)
        automatic = data.get("automatic", False)
        if ("approval" not in data or not (approval is None or isinstance(approval, str))
                or not isinstance(eligible, bool) or not isinstance(automatic, bool)
                or (automatic and not eligible)):
            self.cursor.fail("invalid recorded tool preparation")
            raise asyncio.CancelledError
        if automatic:
            # A private verification prompt can activate a grant without an
            # approval input on tape. Simulate its effect on recorded tools only.
            self.cursor.session._set_approval_state(True)
        return _ReplayPreparedTool(self.cursor, name, approval, eligible)


async def replay(events: list[dict[str, Any]]) -> None:
    """Verify all recorded steps by driving the current agent loop offline."""
    cursor = _Cursor(events)
    first = next((e["data"] for e in events if e["kind"] == "model_request"), {})
    # Older recordings predate the Local-only network permission argument.
    local = any(t.get("name") == "bash" and "network" in t.get("parameters_json_schema", {}).get("properties", {})
                for t in first.get("tools", []))
    definitions = workspace_tool_definitions(local=local)
    names = {t.get("name") for t in first.get("tools", [])}
    definitions = [tool for tool in definitions if tool.name in names]
    if "codebase_status" in names:
        from coding_agent.socraticode import definitions as search_definitions

        definitions.extend(tool for tool in search_definitions() if tool.name in names)
    if "code_intelligence" in names:
        from coding_agent.feedback.providers.lsp import LANGUAGE_TOOL
        definitions.append(LANGUAGE_TOOL)
    definitions.extend(tool for tool in PROJECT_TOOLS if tool.name in names)
    class ReplaySession(AgentSession):
        async def handle(self, message: dict[str, Any]) -> None:
            # The private cassette has no child context or original task IDs.
            # Only an active delegate can acknowledge a recorded correction.
            if (message.get("type") == "steer" and "task_id" in message and cursor.delegating
                    and cursor.output(1).get("type") == "steering_applied"):
                self._record("input", {"message": message})
                self._emit({"type": "steering_applied", "text": message.get("text")})
                cursor.child_steered = cursor.child_approval is not None
            else:
                await super().handle(message)
            # Other inputs can arrive before the stopped child releases its
            # approval. Leave an unrelated child's dialogue uninterrupted.
            event = cursor.output()
            if (cursor.child_steered and cursor.child_approval and event.get("type") == "stage_finished"
                    and event.get("outcome") == "interrupted"):
                cursor.child_approval.cancel()

        def _repair_stop(self) -> bool:
            return bool(cursor.next and cursor.next["kind"] == "verification_stop")

        async def _verify_completion(self) -> Verdict | None:
            await cursor.wait_for_inputs()
            if cursor.next and cursor.next["kind"] == "verification":
                action = cursor.next["data"].get("action")
                if action in {"pass", "blocked", "unverified", "retry"}:
                    # The terminal summary was private and is compared as a placeholder.
                    return Verdict(action, "Recorded verification")
                cursor.fail("invalid recorded verification")
            return None

        async def _before_request(self) -> None:
            await cursor.wait_for_inputs()

        async def _before_tool(self, name: str, arguments: dict[str, Any]) -> tuple[None, None]:
            await cursor.wait_for_inputs()
            return None, None

    session = ReplaySession(
        _ReplayModel(cursor), _ReplayTools(cursor, definitions), lambda _: None, observe=cursor.observe
    )
    cursor.session = session
    closed = False
    try:
        while not cursor.failure:
            event = cursor.next
            if event is None or closed:
                if not closed:
                    cursor.fail("the tape ended before the session closed")
                elif event is not None:
                    cursor.fail("the agent closed before consuming this event")
                break
            if event["kind"] == "input":
                try:
                    message = cursor.input_message(event)
                except (KeyError, TypeError, ValueError):
                    cursor.fail("invalid recorded input message")
                    continue
                position = cursor.position
                await session.handle(message)
                if cursor.position == position:
                    cursor.fail("the agent did not process the recorded input")
            elif event["kind"] == "session_close":
                closed = True
                await session.close()
            else:
                try:
                    # These providers rely only on recorded events. If nothing can
                    # advance the cursor, report the first step still pending.
                    await asyncio.wait_for(cursor.changed.wait(), timeout=2)
                except TimeoutError:
                    cursor.fail("the agent did not reach this step")
        if cursor.failure:
            raise cursor.failure
    finally:
        if not closed:
            await session.close()


def _visible_line(text: str) -> str:
    return "".join(character if character.isprintable() else ascii(character)[1:-1] for character in text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay a completed Cipher session offline.")
    parser.add_argument("recording", type=Path)
    args = parser.parse_args(argv)
    try:
        session_id, events = load_recording(args.recording)
        asyncio.run(replay(events))
    except (OSError, ValueError) as error:
        print(_visible_line(f"Replay failed: {error}"), file=sys.stderr)
        return 1

    for event in events:
        data = event["data"]
        if event["kind"] == "tool_outcome" and data["outcome"] == "denied":
            print(_visible_line(f"Step {event['sequence']}: Denied {data['name']}"))
        elif event["kind"] == "output" and data["event"].get("type") == "error":
            print(_visible_line(f"Step {event['sequence']}: Recorded error: {data['event']['message']}"))
    print(_visible_line(f"Replayed {len(events)} steps for session {session_id}."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
