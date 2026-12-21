"""Publish an ordered Cipher session trace through Logfire."""

from __future__ import annotations

import json
import sys
from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from time import time_ns
from typing import TYPE_CHECKING, Any

from opentelemetry import trace
from opentelemetry.context import Context

from coding_agent import trace_payloads
from coding_agent.context.privacy import PRIVATE
from coding_agent.roles import BUILTINS

if TYPE_CHECKING:
    from types import TracebackType

    from logfire import Logfire, ScrubMatch


_RUN_ID = "cipher.run_id"
_PAYLOAD_TEXT = "cipher.payload.text"
_CONVERSATION_ID = "gen_ai.conversation.id"
_REQUEST_MODEL = "gen_ai.request.model"
_INPUT_MESSAGES = "gen_ai.input.messages"
_OUTPUT_MESSAGES = "gen_ai.output.messages"
_TOOL_CALL_ID = "gen_ai.tool.call.id"
_TOOL_NAMES = frozenset({
    "read", "grep", "glob", "write", "edit", "bash", "command_output", "service", "terminal",
    "browser", "verify_http", "code_intelligence", "codebase_search", "codebase_status",
    "lookup_skills", "activate_skill", "skill_resource", "read_memory", "delegate", "review_integration",
})
_OUTCOMES = frozenset({"approved", "completed", "denied", "failed", "interrupted", "steered", "success"})
_AGENT_ROLES = frozenset(role.name for role in BUILTINS)
_AGENT_END = ("completed", "failed", "blocked", "cancelled")
_AGENT_REASONS = {
    "slots": "waiting for a slot",
    "children": "waiting for specialists",
    "dependencies": "waiting for prerequisites",
    "retry": "retrying a temporary error",
    "resume": "waiting to resume",
    "steer": "applying steering",
    "dependency_failed": "prerequisite failed",
    "conflict": "conflicting changes",
    "denied": "permission denied",
}

_START = {
    "model_request": "Cipher model call",
    "tool_action": "Cipher tool action",
    "tool_prepare": "Cipher tool preparation",
    "tool_execute": "Cipher tool execution",
}
_END = {
    "model_response": ("model_request", "completed"),
    "model_error": ("model_request", "failed"),
    "tool_outcome": ("tool_action", "completed"),
    "tool_prepared": ("tool_prepare", "completed"),
    "tool_prepare_error": ("tool_prepare", "failed"),
    "tool_executed": ("tool_execute", "completed"),
    "tool_execute_error": ("tool_execute", "failed"),
}
_INPUT_NAMES = {
    "steer": "Cipher steering received",
    "cancel_prompt": "Cipher prompt cancellation requested",
    "approval": "Cipher approval response received",
}
_OUTPUT_NAMES = {
    "approval_required": "Cipher approval requested",
    "approval_resolved": "Cipher approval resolved",
    "steering_applied": "Cipher steering applied",
    "queued": "Cipher input queued",
    "message": "Cipher answer",
    "error": "Cipher error",
}


def configure_logfire(settings: Mapping[str, str]) -> Logfire | None:
    """Configure the shared tracer when the user supplies a Logfire write token."""
    token = settings.get("LOGFIRE_TOKEN", "").strip()
    if not token or settings.get("LOGFIRE_SEND_TO_LOGFIRE", "").lower() in {"false", "0", "no", "off"}:
        return None

    import logfire

    return logfire.configure(
        token=token,
        send_to_logfire=True,
        service_name="cipher",
        console=False,
        sampling=logfire.SamplingOptions(head=1.0),
        scrubbing=logfire.ScrubbingOptions(callback=_preserve_payload),
    )


class _MaskedPayloadText(str):
    """Mark payload text as already scrubbed without changing its value."""


def _preserve_payload(match: ScrubMatch) -> str | None:
    # Cipher masks credentials in payloads before splitting them. The SDK's word-based
    # scrubbing would otherwise drop text that merely mentions sessions or passwords.
    if match.path[:2] == ("attributes", _PAYLOAD_TEXT) and isinstance(match.value, str):
        return _MaskedPayloadText(match.value)
    return None


def _metrics(
    data: dict[str, Any], prefix: str, *, counts: tuple[str, ...], costs: tuple[str, ...] = (),
) -> dict[str, int | float]:
    # Agent reports also contain prompts, paths and tool output. Only project
    # numeric fields, leaving unknown prices absent instead of assuming zero.
    result: dict[str, int | float] = {}
    for key in counts:
        value = data.get(key)
        if type(value) is int and 0 <= value < 2**63:
            result[f"{prefix}.{key}"] = value
    for key in costs:
        value = data.get(key)
        if type(value) in (int, float) and 0 <= value <= sys.float_info.max:
            result[f"{prefix}.{key}"] = float(value)
    return result


@dataclass
class _AgentSpan:
    span: trace.Span
    interval: trace.Span | None = None


@dataclass
class _Turn:
    span: trace.Span
    messages: list[dict[str, Any]] = field(default_factory=list)
    history_start: int | None = None
    last_response_index: int | None = None
    answer: str | None = None
    usage: Counter[str] = field(default_factory=Counter)
    private: bool = False
    model_calls: int = 0
    tools: Counter[str] = field(default_factory=Counter)
    checks: Counter[str] = field(default_factory=Counter)
    repairs: int = 0
    verification: str | None = None
    shared_text: dict[str, str] = field(default_factory=dict)
    chat_input: str | None = None
    pending_chats: list[tuple[trace.Span, str, int]] = field(default_factory=list)
    agent_numbers: dict[str, int] = field(default_factory=dict)
    agents: dict[str, _AgentSpan] = field(default_factory=dict)

    def tool_messages(self) -> list[dict[str, Any]]:
        # Rebuild the public transcript without steering, discarded drafts,
        # or payloads from before the turn became private.
        tools = []
        for message in self.messages:
            parts = []
            for part in message["parts"]:
                if part["type"] == "tool_call":
                    parts.append({**part, "arguments": {}})
                elif part["type"] == "tool_call_response":
                    parts.append({**part, "result": PRIVATE})
            if parts:
                tools.append({"role": message["role"], "parts": parts})
        return tools

    def summary(self, outcome: str, error_type: str | None) -> str:
        parts = [outcome.capitalize()]
        if error_type and error_type.isidentifier():
            parts.append(error_type)
        parts.append(f"{self.model_calls} model call" + ("" if self.model_calls == 1 else "s"))
        if self.agent_numbers:
            parts.append(f"{len(self.agent_numbers)} specialist" + ("" if len(self.agent_numbers) == 1 else "s"))
        parts.extend(f"{action} ×{count}" for action, count in self.tools.items())
        parts.extend(f"{check} ×{count}" for check, count in self.checks.items())
        if self.repairs:
            parts.append(f"{self.repairs} repair attempt" + ("" if self.repairs == 1 else "s"))
        if self.verification:
            parts.append(f"Verification {self.verification}")
        return " · ".join(parts)


class SessionTrace:
    def __init__(
        self,
        session_id: str,
        *,
        payload_chunks: Callable[[dict[str, Any]], Sequence[str]] | None = None,
        session_envelope: bool = True,
        requested_model: str | None = None,
        tracer: trace.Tracer | None = None,
        share_messages: bool = False,
    ) -> None:
        self.share_messages = share_messages
        self._tracer = tracer if tracer is not None else trace.get_tracer("cipher")
        self._session_id = session_id
        self._payload_chunks = payload_chunks
        self._session_envelope = session_envelope
        self._requested_model = requested_model
        self._queued: deque[tuple[trace.Span, trace.Span]] = deque()
        self._turn: _Turn | None = None
        self._turn_number = 0
        self._active: dict[str, trace.Span] = {}
        self._tool_arguments: str | None = None
        self._end_sequence = 0
        self._outcome = "completed"

    def __enter__(self) -> SessionTrace:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None and issubclass(exc_type, Exception):
            self._outcome = "failed"
        elif exc_type is not None or self._active or self._turn is not None:
            self._outcome = "interrupted"
        if self._turn is not None:
            outcome = "failed" if self._outcome == "failed" else "interrupted"
            self.finish_turn(outcome, exc_type.__name__ if exc_type is not None else None)
        self._interrupt_steps()
        while self._queued:
            self.cancel_queued()

    def queue_prompt(self) -> None:
        self._turn_number += 1
        attributes = {
            _RUN_ID: self._session_id,
            _CONVERSATION_ID: self._session_id,
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "Cipher",
            "gen_ai.agent.call.id": f"{self._session_id}:{self._turn_number}",
        }
        if self._requested_model:
            attributes[_REQUEST_MODEL] = self._requested_model
        # Worker prompts are independent traces. Eval cases inherit their enclosing span.
        context = Context() if self._session_envelope else None
        span = self._tracer.start_span("invoke_agent Cipher", context=context, attributes=attributes)
        queue = self._tracer.start_span("Cipher prompt queue", context=self._context(span),
                                        attributes={_RUN_ID: self._session_id})
        self._queued.append((span, queue))

    def cancel_queued(self) -> None:
        if self._queued:
            span, queue = self._queued.popleft()
            for pending in (queue, span):
                self._set_outcome(pending, "cancelled")
                pending.end()

    def start_turn(self, prompt: str) -> None:
        if not self._queued:
            self.queue_prompt()
        span, queue = self._queued.popleft()
        queue.end()
        self._turn = _Turn(span, [self._text_message("user", prompt)], private=prompt == PRIVATE)

    def finish_turn(self, outcome: str, error_type: str | None = None) -> None:
        turn = self._turn
        if turn is None:
            return
        self._interrupt_steps()
        self._turn = None
        try:
            self._finish_chats(turn)
            self._finish_turn_span(turn, outcome, error_type)
        finally:
            turn.span.end()

    def _finish_chats(self, turn: _Turn) -> None:
        # Logfire can reconstruct Messages from child chat spans. A sensitive
        # answer vetoes sharing even the first request, so finalize these
        # together, retaining the actual end time of each provider call.
        prompt = turn.shared_text.get("user")
        answer = turn.shared_text.get("assistant")
        for index, (span, inputs, ended) in enumerate(turn.pending_chats):
            try:
                if prompt:
                    messages = json.loads(inputs)
                    if messages and messages[0] == self._text_message("user", PRIVATE):
                        messages[0] = self._text_message("user", prompt)
                        span.set_attribute(_INPUT_MESSAGES, trace_payloads.native_messages(messages))
                if answer and index == len(turn.pending_chats) - 1:
                    span.set_attribute(_OUTPUT_MESSAGES, trace_payloads.native_messages([
                        self._text_message("assistant", answer),
                    ]))
            finally:
                span.end(end_time=ended)

    def _finish_turn_span(self, turn: _Turn, outcome: str, error_type: str | None) -> None:
        # Keep totals separate from the per-call usage that Logfire sums for billing.
        turn.span.set_attributes(turn.usage)
        if turn.agent_numbers:
            turn.span.set_attribute("cipher.agent.count", len(turn.agent_numbers))
        if turn.checks or turn.verification:
            turn.span.set_attribute("cipher.repairs", turn.repairs)
        if turn.verification:
            turn.span.set_attribute("cipher.verification", turn.verification)
        messages = turn.messages
        answer = turn.answer
        if turn.private:
            # A workspace can become private midway through a turn. Rebuild both
            # fields from known activity instead of quoting earlier message parts.
            prompt = turn.shared_text.get("user") or f"Private request · Turn {self._turn_number}"
            messages = [self._text_message("user", prompt)]
            activity = turn.summary(outcome, error_type)
            answer = turn.shared_text.get("assistant") or activity
            turn.span.set_attribute("cipher.private", True)
            turn.span.set_attribute("cipher.activity", activity)
            if turn.shared_text:
                history = [*messages, *turn.tool_messages()]
                if "assistant" in turn.shared_text:
                    history.append(self._text_message("assistant", answer))
                turn.span.set_attribute("pydantic_ai.all_messages", trace_payloads.native_messages(history))
        elif answer is not None and turn.last_response_index is not None:
            messages = messages[:turn.last_response_index]
        turn.span.set_attribute(_INPUT_MESSAGES, trace_payloads.native_messages(messages))
        if answer is not None:
            output = trace_payloads.native_messages([self._text_message("assistant", answer)])
            turn.span.set_attribute(_OUTPUT_MESSAGES, output)
            if turn.private and "assistant" in turn.shared_text:
                # Use the same bounded, masked text in Logfire's run preview.
                turn.span.set_attribute("final_result", json.loads(output)[0]["parts"][0]["content"])
        turn.span.set_attribute("cipher.end_sequence", self._end_sequence)
        self._set_outcome(turn.span, outcome)
        if outcome == "failed":
            self._outcome = "failed"
            self._set_error_type(turn.span, error_type)
        elif outcome == "interrupted" and self._outcome != "failed":
            self._outcome = "interrupted"

    def observe(self, kind: str, data: dict[str, Any], *, tool_call_id: str | None = None) -> None:
        event = {"sequence": self._end_sequence + 1, "kind": kind, "time_ns": time_ns(), "data": data}
        self._record(event, tool_call_id)

    def record(self, event: dict[str, Any]) -> None:
        self._record(event, None)

    def _record(self, event: dict[str, Any], tool_call_id: str | None) -> None:
        kind = event["kind"]
        data = event["data"]
        self._end_sequence = event["sequence"]
        if self._turn and data.get("private"):
            self._turn.private = True
        if kind in _START:
            self._start_step(event, tool_call_id)
        elif kind in _END:
            self._end_step(event, tool_call_id)
        elif kind == "model_retry" and self._turn:
            span = self._span("Cipher retrying model request", event, self._turn.span)
            span.set_attributes(_metrics(data, "cipher.retry", counts=("attempt",)))
            span.end(end_time=event["time_ns"])
        elif kind == "agent" and self._turn:
            self._record_agent(self._turn, event)
        elif kind == "usage":
            span = self._span("Cipher session usage", event, self._parent())
            span.set_attributes(_metrics(data, "cipher.session", counts=("tokens", "elapsed_ms"),
                                         costs=("model_cost", "infrastructure_cost")))
            span.end(end_time=event["time_ns"])
        elif kind == "verdict" and self._turn:
            status = data.get("status")
            if status not in ("pass", "unverified", "retry", "blocked"):
                return
            self._turn.verification = status
            metrics = _metrics(data, "cipher", counts=("repairs",))
            if "cipher.repairs" in metrics:
                self._turn.repairs = int(metrics["cipher.repairs"])
            span = self._span(f"Cipher verification · {status}", event, self._turn.span)
            span.set_attributes(metrics)
            span.set_attribute("cipher.verification", status)
            if status in ("blocked", "unverified"):
                span.set_status(trace.StatusCode.ERROR)
            span.end(end_time=event["time_ns"])
        elif kind == "check_result":
            # The scheduler reports completed checks, including time spent
            # waiting for approval. Backdate the span to the measured start.
            start = event["time_ns"] - data["duration_ms"] * 1_000_000
            span = self._span("Cipher verification check", {**event, "time_ns": start}, self._parent())
            span.set_attributes({f"cipher.check.{key}": value for key, value in data.items()})
            if data["status"] == "failed":
                span.set_status(trace.StatusCode.ERROR)
            span.end(end_time=event["time_ns"])
            if self._turn and not data["baseline"]:
                self._turn.checks[f"{data['name']} {data['status']}"] += 1
                self._turn.repairs = data["repairs"]
        elif self._turn and kind in ("verification", "verification_stop"):
            self._turn.verification = "blocked" if kind == "verification_stop" else data["action"]
        elif self._turn and kind == "turn_text" and self.share_messages:
            self._turn.shared_text = data
        elif kind == "approval_decision":
            span = self._span("Cipher approval decision", event, self._tool_parent())
            decision = data.get("decision")
            if decision in ("approved", "denied", "steered"):
                span.set_attribute("cipher.outcome", decision)
            if tool_call_id:
                span.set_attribute("cipher.tool.call_id", tool_call_id)
            self._record_payload(span, event)
            span.end(end_time=event["time_ns"])
        elif kind == "session_close":
            self._outcome = self._outcome_from(data, self._outcome)
        elif kind in ("input", "output"):
            self._record_protocol_event(event)

    def _record_agent(self, turn: _Turn, event: dict[str, Any]) -> None:
        data = event["data"]
        task, parent, status = data.get("id"), data.get("parent_id"), data.get("status")
        if not isinstance(task, str) or not task or not isinstance(parent, str):
            return
        if status not in ("queued", "running", "waiting", *_AGENT_END):
            return
        # Task IDs and custom role names are free text. Resolve the hierarchy
        # locally, keeping each specialist's intervals outside the root's steps.
        number = turn.agent_numbers.setdefault(task, len(turn.agent_numbers) + 1)
        agent = turn.agents.get(task)
        if agent is None:
            role = data.get("role")
            if not isinstance(role, str) or role not in _AGENT_ROLES:
                role = "custom"
            supervisor = turn.agents.get(parent)
            span = self._span(f"Cipher agent {number} · {role}", event, supervisor.span if supervisor else turn.span,
                              attributes={"cipher.agent.index": number, "cipher.agent.role": role,
                                          "cipher.agent.parent": turn.agent_numbers.get(parent, 0)})
            agent = turn.agents[task] = _AgentSpan(span)
        if agent.interval:
            agent.interval.end(end_time=event["time_ns"])

        reason = data.get("reason")
        label = _AGENT_REASONS.get(reason) if isinstance(reason, str) else None
        name = f"Cipher agent {status}" + (f" · {label}" if label else "")
        agent.interval = self._span(name, event, agent.span)
        agent.interval.set_attribute("cipher.agent.status", status)
        if label:
            agent.interval.set_attribute("cipher.agent.reason", reason)
        metrics = _metrics(data, "cipher.agent", counts=("depth", "retries", "repairs", "tokens", "elapsed_ms"),
                           costs=("cost",))
        agent.interval.set_attributes(metrics)
        if status in _AGENT_END:
            agent.span.set_attributes(metrics)
            agent.span.set_attribute("cipher.end_sequence", event["sequence"])
            self._set_outcome(agent.span, status)
            if status in ("failed", "blocked"):
                agent.interval.set_status(trace.StatusCode.ERROR)
            agent.interval.end(end_time=event["time_ns"])
            agent.span.end(end_time=event["time_ns"])
            del turn.agents[task]

    def _start_step(self, event: dict[str, Any], tool_call_id: str | None) -> None:
        kind = event["kind"]
        data = event["data"]
        span_name = _START[kind]
        span_kind = trace.SpanKind.INTERNAL
        attributes: dict[str, str | int] = {}
        parent = self._tool_parent()
        tool = data.get("name") or data.get("tool_name")
        safe_tool = tool if isinstance(tool, str) and tool in _TOOL_NAMES else None
        if safe_tool is not None:
            attributes["cipher.tool"] = safe_tool
        if tool_call_id:
            attributes["cipher.tool.call_id"] = tool_call_id

        if self._turn is not None:
            if kind == "model_request":
                self._turn.model_calls += 1
                span_name = f"chat {self._requested_model}" if self._requested_model else "chat"
                span_kind = trace.SpanKind.CLIENT
                parent = self._turn.span
                if self._turn.history_start is None:
                    self._turn.history_start = max(0, len(data["messages"]) - 1)
                attributes.update(trace_payloads.native_request_attributes(data, history_start=self._turn.history_start))
                if self.share_messages and self._turn.private:
                    self._turn.chat_input = str(attributes[_INPUT_MESSAGES])
                attributes["gen_ai.operation.name"] = "chat"
                attributes[_CONVERSATION_ID] = self._session_id
                if self._requested_model:
                    attributes[_REQUEST_MODEL] = self._requested_model
                for key in ("gen_ai.system_instructions", "gen_ai.tool.definitions"):
                    if key in attributes:
                        parent.set_attribute(key, attributes[key])
            elif kind == "tool_action":
                self._tool_arguments = trace_payloads.native_arguments(data["arguments"])
            elif kind == "tool_execute":
                span_name = f"execute_tool {safe_tool}" if safe_tool else "execute_tool"
                parent = self._turn.span
                attributes["gen_ai.operation.name"] = "execute_tool"
                attributes[_CONVERSATION_ID] = self._session_id
                if safe_tool:
                    attributes["gen_ai.tool.name"] = safe_tool
                    attributes["gen_ai.tool.type"] = "function"
                if tool_call_id:
                    attributes[_TOOL_CALL_ID] = tool_call_id
                if self._tool_arguments is not None:
                    attributes["gen_ai.tool.call.arguments"] = self._tool_arguments

        span = self._span(span_name, event, parent, kind=span_kind, attributes=attributes)
        self._active[kind] = span
        self._record_payload(span, event)

    def _end_step(self, event: dict[str, Any], tool_call_id: str | None) -> None:
        kind = event["kind"]
        data = event["data"]
        start, default = _END[kind]
        span = self._active.pop(start, None)
        if span is None:
            span = self._span(_START[start], event, self._parent())

        if self._turn is not None:
            if kind == "model_response":
                attributes = trace_payloads.native_response_attributes(data)
                span.set_attributes(attributes)
                for key, value in attributes.items():
                    if key.startswith("gen_ai.usage.") and isinstance(value, int):
                        self._turn.usage[key.replace("gen_ai.usage.", "gen_ai.aggregated_usage.", 1)] += value
                self._turn.last_response_index = len(self._turn.messages)
                output = attributes.get(_OUTPUT_MESSAGES)
                if isinstance(output, str):
                    self._turn.messages.extend(
                        {"role": message["role"], "parts": message["parts"]} for message in json.loads(output)
                    )
                for key in ("gen_ai.provider.name", "gen_ai.response.model"):
                    if key in attributes:
                        self._turn.span.set_attribute(key, attributes[key])
            elif kind == "tool_executed":
                span.set_attribute("gen_ai.tool.call.result", trace_payloads.native_arguments(data["result"]))
            elif kind == "tool_outcome":
                self._tool_arguments = None
                name = data["name"] if data["name"] in _TOOL_NAMES else "other"
                self._turn.tools[f"{name} {self._outcome_from(data, default)}"] += 1
                if tool_call_id:
                    self._turn.messages.append({
                        "role": "tool",
                        "parts": [{
                            "type": "tool_call_response",
                            "id": tool_call_id,
                            "name": data["name"],
                            "result": data["content"],
                        }],
                    })

        self._record_payload(span, event)
        span.set_attribute("cipher.end_sequence", event["sequence"])
        outcome = self._outcome_from(data, default)
        if data.get("type") == "CancelledError":
            outcome = "interrupted"
        self._set_outcome(span, outcome)
        if outcome == "failed":
            self._set_error_type(span, data.get("type"))
        if start == "model_request" and self._turn and self._turn.chat_input is not None:
            self._turn.pending_chats.append((span, self._turn.chat_input, event["time_ns"]))
            self._turn.chat_input = None
            return
        span.end(end_time=event["time_ns"])

    def _record_protocol_event(self, event: dict[str, Any]) -> None:
        data = event["data"]
        if event["kind"] == "input":
            message = data["message"]
            names = _INPUT_NAMES
        else:
            message = data["event"]
            names = _OUTPUT_NAMES
        kind = message.get("type")
        name = names.get(kind) if isinstance(kind, str) else None
        if name is None:
            return
        if name == "Cipher answer" and message.get("role") != "assistant":
            return

        parent = self._parent()
        if self._turn is None or (kind == "queued" and message.get("kind") == "prompt"):
            return
        if kind in ("approval", "approval_required", "approval_resolved"):
            parent = self._tool_parent()

        if self._turn is not None:
            if name == "Cipher answer":
                self._turn.answer = message["text"]
            elif kind == "steering_applied":
                self._turn.messages.append(self._text_message("user", message["text"]))

        span = self._span(name, event, parent)
        if name == "Cipher error":
            span.set_status(trace.StatusCode.ERROR)
            self._outcome = "failed"
        elif kind == "approval" and isinstance(message.get("approved"), bool):
            span.set_attribute("cipher.approved", message["approved"])
        if kind == "steer" and "task_id" in message:
            task_id = message["task_id"]
            if self._turn and isinstance(task_id, str) and task_id in self._turn.agent_numbers:
                span.set_attribute("cipher.agent.index", self._turn.agent_numbers[task_id])
        elif kind != "cancel_prompt":
            self._record_payload(span, event)
        span.end(end_time=event["time_ns"])

    def _record_payload(self, parent: trace.Span, event: dict[str, Any]) -> None:
        if self._payload_chunks is None:
            return
        try:
            chunks = self._payload_chunks(event)
        except (TypeError, ValueError, RecursionError):
            parent.set_attribute("cipher.payload.unavailable", True)
            return
        for part, chunk in enumerate(chunks, start=1):
            span = self._span("Cipher payload", event, parent)
            span.set_attributes({
                "cipher.payload.part": part,
                "cipher.payload.parts": len(chunks),
                _PAYLOAD_TEXT: chunk,
            })
            span.end(end_time=event["time_ns"])

    def _span(
        self,
        name: str,
        event: dict[str, Any],
        parent: trace.Span | None,
        *,
        kind: trace.SpanKind = trace.SpanKind.INTERNAL,
        attributes: Mapping[str, str | int] | None = None,
    ) -> trace.Span:
        return self._tracer.start_span(
            name,
            context=self._context(parent),
            kind=kind,
            start_time=event["time_ns"],
            attributes={
                **(attributes or {}),
                _RUN_ID: self._session_id,
                "cipher.sequence": event["sequence"],
                "cipher.kind": event["kind"],
            },
        )

    def _tool_parent(self) -> trace.Span | None:
        return self._active.get("tool_action") or self._parent()

    def _parent(self) -> trace.Span | None:
        return self._turn.span if self._turn is not None else None

    def _interrupt_steps(self) -> None:
        if self._turn:
            for agent in reversed(self._turn.agents.values()):
                if agent.interval:
                    agent.interval.end()
                self._set_outcome(agent.span, "interrupted")
                agent.span.end()
            self._turn.agents.clear()
        for span in reversed(self._active.values()):
            self._set_outcome(span, "interrupted")
            span.end()
        self._active.clear()
        self._tool_arguments = None

    @staticmethod
    def _context(parent: trace.Span | None) -> Context | None:
        return trace.set_span_in_context(parent) if parent is not None else None

    @staticmethod
    def _text_message(role: str, text: str) -> dict[str, Any]:
        return {"role": role, "parts": [{"type": "text", "content": text}]}

    @staticmethod
    def _set_error_type(span: trace.Span, error_type: object) -> None:
        if isinstance(error_type, str) and error_type.isidentifier():
            span.set_attribute("error.type", error_type)

    @staticmethod
    def _outcome_from(data: dict[str, Any], default: str) -> str:
        value = data.get("outcome")
        return value if isinstance(value, str) and value in _OUTCOMES else default

    @staticmethod
    def _set_outcome(span: trace.Span, outcome: str) -> None:
        span.set_attribute("cipher.outcome", outcome)
        if outcome == "failed":
            span.set_status(trace.StatusCode.ERROR)
