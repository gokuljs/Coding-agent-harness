"""Publish an ordered Cipher session trace through Logfire."""

from __future__ import annotations

import sys
from collections import Counter, deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from time import time_ns
from typing import TYPE_CHECKING, Any

from opentelemetry import trace
from opentelemetry.context import Context

from coding_agent import trace_payloads
from coding_agent.roles import BUILTINS
from coding_agent.settings import KEYS
from coding_agent.trace_transcript import ScreenedText, Transcript, publish, sandbox_activity, text_message

if TYPE_CHECKING:
    from types import TracebackType

    from logfire import Logfire, ScrubMatch


_RUN_ID = "cipher.run_id"
_CONVERSATION_ID = "gen_ai.conversation.id"
_REQUEST_MODEL = "gen_ai.request.model"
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


def _screened_text(match: ScrubMatch) -> str | None:
    # Logfire otherwise drops whole answers and JSON chunks for words like
    # "session". Ordinary strings, including other integrations, keep SDK defaults.
    if isinstance(match.value, ScreenedText) and match.path in (
        ("attributes", "cipher.transcript"), ("attributes", "final_result"),
        ("attributes", "cipher.sandbox.activity"),
        ("attributes", "gen_ai.tool.call.arguments"), ("attributes", "gen_ai.tool.call.result"),
    ):
        return str(match.value)
    return None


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
        scrubbing=logfire.ScrubbingOptions(callback=_screened_text),
    )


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
    child: SessionTrace | None = None
    attempts: int = 0
    requested_model: str | None = None
    state: tuple[str, str | None] | None = None


@dataclass
class _Turn:
    span: trace.Span
    transcript: Transcript | None = None
    specialists: list[tuple[trace.Span, Transcript]] = field(default_factory=list)
    usage: Counter[str] = field(default_factory=Counter)
    model_calls: int = 0
    tools: Counter[str] = field(default_factory=Counter)
    checks: Counter[str] = field(default_factory=Counter)
    repairs: int = 0
    verification: str | None = None
    agent_numbers: dict[str, int] = field(default_factory=dict)
    agents: dict[str, _AgentSpan] = field(default_factory=dict)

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


@dataclass(frozen=True)
class Invocation:
    run_id: str
    source: str
    execution: str
    resumed: bool


class _RunTracer:
    """Tag every span, including deferred transcript details and specialist calls."""

    def __init__(self, tracer, session_id: str, invocation: Invocation):
        self.tracer = tracer
        self.attributes = {
            _RUN_ID: invocation.run_id,
            _CONVERSATION_ID: session_id,
            "cipher.source": invocation.source,
            "cipher.execution": invocation.execution,
            "cipher.resumed": invocation.resumed,
        }

    def start_span(self, name, *, attributes=None, **kwargs):
        return self.tracer.start_span(name, attributes={**(attributes or {}), **self.attributes}, **kwargs)


class SessionTrace:
    def __init__(
        self,
        session_id: str,
        *,
        session_envelope: bool = True,
        requested_model: str | None = None,
        tracer: trace.Tracer | None = None,
        share_messages: bool = False,
        invocation: Invocation | None = None,
        settings: Mapping[str, str] | None = None,
    ) -> None:
        self.share_messages = share_messages
        self._stopped = False
        self._tracer = tracer if tracer is not None else trace.get_tracer("cipher")
        if invocation:
            self._tracer = _RunTracer(self._tracer, session_id, invocation)
        self._run_id = invocation.run_id if invocation else session_id
        self._session_id = session_id
        self._session_envelope = session_envelope
        self._credentials: set[str] = set()
        self.protect_settings(settings or {})
        self._requested_model = self._model_label(requested_model)
        self._queued: deque[tuple[trace.Span, trace.Span]] = deque()
        self._turn: _Turn | None = None
        self._turn_number = 0
        self._attempt = 0
        self._active: dict[str, trace.Span] = {}
        self._checks: dict[int, trace.Span] = {}
        self._end_sequence = 0
        self._outcome = "completed"

    def protect_settings(self, settings: Mapping[str, str]) -> None:
        # Retain earlier keys for echoed messages after a switch. Never export settings.
        for key in (*KEYS.values(), "LOGFIRE_TOKEN", "GEMINI_API_KEY", "MODAL_PROXY_TOKEN_SECRET",
                    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
            if value := settings.get(key, "").strip():
                self._credentials.add(value)

    def _model_label(self, value: str | None) -> str | None:
        if not isinstance(value, str) or "://" in value or any(key in value for key in self._credentials):
            return None
        return trace_payloads.model_label(value)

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

    def stop(self) -> None:
        """Discard buffered text on opt-out, including any active specialist transcripts."""
        if self._stopped:
            return
        self._stopped = True
        self.share_messages = False
        if self._turn:
            self._turn.transcript = None
            self._turn.specialists.clear()
            for agent in self._turn.agents.values():
                if agent.child:
                    agent.child.stop()
        self._interrupt_steps()
        if self._attempt:
            # The parent owns the specialist's span and closes it once.
            self._turn = None
        else:
            self.finish_turn("interrupted")
        while self._queued:
            self.cancel_queued()

    def queue_prompt(self) -> None:
        if self._stopped:
            return
        self._turn_number += 1
        attributes = {
            _RUN_ID: self._run_id,
            _CONVERSATION_ID: self._session_id,
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "Cipher",
            "gen_ai.agent.call.id": f"{self._run_id}:{self._turn_number}",
        }
        if self._requested_model:
            attributes[_REQUEST_MODEL] = self._requested_model
        # Worker prompts are independent traces. Eval cases inherit their enclosing span.
        context = Context() if self._session_envelope else None
        span = self._tracer.start_span("invoke_agent Cipher", context=context, attributes=attributes)
        queue = self._tracer.start_span("Cipher prompt queue", context=self._context(span),
                                        attributes={_RUN_ID: self._run_id})
        self._queued.append((span, queue))

    def cancel_queued(self) -> None:
        if self._queued:
            span, queue = self._queued.popleft()
            for pending in (queue, span):
                self._set_outcome(pending, "cancelled")
                pending.end()

    def start_turn(self, prompt: str) -> None:
        if self._stopped:
            return
        if not self._queued:
            self.queue_prompt()
        span, queue = self._queued.popleft()
        queue.end()
        self._turn = _Turn(span, Transcript(prompt) if self.share_messages else None)

    def specialist(self, task: str, prompt: str, model: str | None) -> SessionTrace | None:
        # The scheduler owns the assignment span. Each attempt gets isolated
        # in-flight steps so simultaneous agents cannot close each other's calls.
        turn = self._turn
        if not turn or task not in turn.agents:
            return None
        agent = turn.agents[task]
        if agent.child:
            agent.child._interrupt_steps()
        agent.attempts += 1
        child = SessionTrace(self._session_id, tracer=self._tracer, share_messages=self.share_messages,
                             requested_model=self._model_label(model or agent.requested_model))
        child._credentials = self._credentials
        child._run_id = self._run_id
        # Sum all attempts in the prompt. Only chat spans publish billable costs.
        child._turn = _Turn(agent.span, usage=turn.usage)
        child._attempt = agent.attempts
        if turn.transcript:
            child._turn.transcript = Transcript(prompt)
            turn.specialists.append((agent.span, child._turn.transcript))
        agent.child = child
        return child

    def finish_turn(self, outcome: str, error_type: str | None = None) -> None:
        turn = self._turn
        if turn is None:
            return
        self._interrupt_steps()
        self._turn = None
        try:
            self._finish_turn_span(turn, outcome, error_type)
        finally:
            turn.span.end()

    def _finish_turn_span(self, turn: _Turn, outcome: str, error_type: str | None) -> None:
        # Keep totals separate from the per-call usage that Logfire sums for billing.
        turn.span.set_attributes(turn.usage)
        if turn.agent_numbers:
            turn.span.set_attribute("cipher.agent.count", len(turn.agent_numbers))
        if turn.checks or turn.verification:
            turn.span.set_attribute("cipher.repairs", turn.repairs)
        if turn.verification:
            turn.span.set_attribute("cipher.verification", turn.verification)
        turn.span.set_attribute("cipher.activity", turn.summary(outcome, error_type))
        if turn.transcript:
            publish(self._tracer, turn.span, [(turn.span, turn.transcript), *turn.specialists],
                    credentials=self._credentials)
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
        if self._stopped:
            return
        kind = event["kind"]
        data = event["data"]
        self._end_sequence = event["sequence"]
        if tool_call_id:
            transcript = self._turn.transcript if self._turn else None
            tool_call_id = transcript.tool_id(tool_call_id) if transcript else None
        if kind in _START:
            self._start_step(event, tool_call_id)
        elif kind in _END:
            self._end_step(event, tool_call_id)
        elif kind == "model_switch":
            choice = data.get("choice")
            if choice not in ("continue", "fresh"):
                return
            attributes = {_CONVERSATION_ID: self._session_id, "cipher.history_choice": choice}
            if data.get("provider") in KEYS:
                attributes["gen_ai.provider.name"] = data["provider"]
            model = self._model_label(data.get("model"))
            if model:
                attributes[_REQUEST_MODEL] = model
            if choice == "continue":
                self._requested_model = model
            span = self._span("Cipher model switch", event, self._parent(), attributes=attributes)
            span.end(end_time=event["time_ns"])
        elif kind == "sandbox_activity":
            span = self._span("Cipher sandbox activity", event, self._tool_parent(),
                              attributes={_CONVERSATION_ID: self._session_id})
            try:
                if self.share_messages:
                    transcript = self._turn.transcript if self._turn else None
                    sandbox_activity(self._tracer, span, event["time_ns"], data, transcript, self._credentials)
            finally:
                span.end(end_time=event["time_ns"])
        elif kind == "model_retry" and self._turn:
            parent = self._active.get("model_request") or self._turn.span
            span = self._span("Cipher retrying model request", event, parent)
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
        elif kind == "check_result" and self._turn:
            self._record_check(self._turn, event)
        elif self._turn and kind in ("verification", "verification_stop"):
            self._turn.verification = "blocked" if kind == "verification_stop" else data["action"]
        elif kind == "approval_decision":
            span = self._span("Cipher approval decision", event, self._tool_parent())
            decision = data.get("decision")
            if decision in ("approved", "denied", "steered"):
                span.set_attribute("cipher.outcome", decision)
            if tool_call_id:
                span.set_attribute("cipher.tool.call_id", tool_call_id)
            span.end(end_time=event["time_ns"])
        elif kind == "session_close":
            self._outcome = self._outcome_from(data, self._outcome)
        elif kind in ("input", "output"):
            self._record_protocol_event(event)

    def _record_check(self, turn: _Turn, event: dict[str, Any]) -> None:
        data = event["data"]
        key = data["run_key"]
        status = data["status"]
        attributes = {f"cipher.check.{k}": v for k, v in data.items() if k != "run_key"}
        span = self._checks.pop(key, None)
        if status == "running":
            # Stale checks can lose their final callback before a run ID is reused.
            if span is not None:
                self._interrupt_check(span)
            self._checks[key] = self._span("Cipher verification check", event, turn.span, attributes=attributes)
            return

        if span is None:
            # The scheduler can deny a check without starting its provider.
            start = event["time_ns"] - data["duration_ms"] * 1_000_000
            span = self._span("Cipher verification check", {**event, "time_ns": start}, turn.span)
        span.set_attributes(attributes)
        self._set_outcome(span, status)
        span.end(end_time=event["time_ns"])
        if not data["baseline"]:
            turn.checks[f"{data['name']} {status}"] += 1
            turn.repairs = data["repairs"]

    def _record_agent(self, turn: _Turn, event: dict[str, Any]) -> None:
        data = event["data"]
        task, parent, status = data.get("id"), data.get("parent_id"), data.get("status")
        if not isinstance(task, str) or not task or not isinstance(parent, str):
            return
        if status not in ("queued", "running", "waiting", *_AGENT_END):
            return
        # Task IDs and custom role names are free text. Resolve the hierarchy locally.
        known = task in turn.agent_numbers
        number = turn.agent_numbers.setdefault(task, len(turn.agent_numbers) + 1)
        agent = turn.agents.get(task)
        reason = data.get("reason")
        label = _AGENT_REASONS.get(reason) if isinstance(reason, str) else None
        if agent is not None and agent.state == (status, label):
            # Tool and check progress also produce scheduler updates. Do not
            # restart the running interval for every one of those updates.
            return
        if agent is None:
            role = data.get("role")
            if not isinstance(role, str) or role not in _AGENT_ROLES:
                role = "custom"
            supervisor = turn.agents.get(parent)
            caller = supervisor.child if supervisor else self
            delegate = caller._active.get("tool_execute") if caller else None
            owner = delegate or (supervisor.span if supervisor else turn.span)
            if known and status in _AGENT_END:
                # A completed assignment can still fail to merge or be discarded.
                # Preserve its identity without counting another agent invocation.
                span = self._span("Cipher integration result", event, owner,
                                  attributes={"cipher.agent.index": number})
                if label:
                    span.set_attribute("cipher.agent.reason", reason)
                self._set_outcome(span, status)
                if status == "blocked":
                    span.set_status(trace.StatusCode.ERROR)
                span.end(end_time=event["time_ns"])
                return
            span = self._span(f"Cipher agent {number} · {role}", event, owner, attributes={
                "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": role,
                _CONVERSATION_ID: self._session_id, "cipher.agent.index": number, "cipher.agent.role": role,
                "cipher.agent.parent": turn.agent_numbers.get(parent, 0),
            })
            agent = turn.agents[task] = _AgentSpan(span, requested_model=caller._requested_model if caller else None)
        if agent.interval:
            agent.interval.end(end_time=event["time_ns"])

        agent.state = (status, label)
        name = f"Cipher agent {status}" + (f" · {label}" if label else "")
        agent.interval = self._span(name, event, agent.span)
        agent.interval.set_attribute("cipher.agent.status", status)
        if label:
            agent.interval.set_attribute("cipher.agent.reason", reason)
        metrics = _metrics(data, "cipher.agent", counts=("depth", "retries", "repairs", "tokens", "elapsed_ms"),
                           costs=("cost",))
        agent.interval.set_attributes(metrics)
        if status in _AGENT_END:
            if agent.child:
                agent.child._interrupt_steps()
                agent.span.set_attribute("cipher.agent.attempts", agent.attempts)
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
                attributes["gen_ai.operation.name"] = "chat"
                if data.get("purpose") in ("memory", "summary"):
                    attributes["cipher.context.operation"] = data["purpose"]
                attributes[_CONVERSATION_ID] = self._session_id
                if self._requested_model:
                    attributes[_REQUEST_MODEL] = self._requested_model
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
        span = self._span(span_name, event, parent, kind=span_kind, attributes=attributes)
        self._active[kind] = span
        if not self._turn or not self._turn.transcript:
            return
        if kind in ("tool_action", "tool_execute") and tool_call_id:
            self._turn.transcript.tools[tool_call_id] = (span, event["time_ns"])
        elif kind == "model_request":
            self._turn.transcript.request(
                span, event["time_ns"], data["messages"], trace_payloads.tool_definitions(data.get("tools", [])),
            )

    def _end_step(self, event: dict[str, Any], tool_call_id: str | None) -> None:
        kind = event["kind"]
        data = event["data"]
        start, default = _END[kind]
        span = self._active.pop(start, None)
        if span is None:
            span = self._span(_START[start], event, self._parent())

        if self._turn is not None:
            if kind == "model_response":
                response = trace_payloads.model_response(data)
                attributes = trace_payloads.response_metrics(response)
                for key in ("gen_ai.provider.name", "gen_ai.response.model"):
                    if key in attributes and not self._model_label(attributes[key]):
                        del attributes[key]
                span.set_attributes(attributes)
                for key, value in attributes.items():
                    if key.startswith("gen_ai.usage.") and isinstance(value, int):
                        self._turn.usage[key.replace("gen_ai.usage.", "gen_ai.aggregated_usage.", 1)] += value
                if self._turn.transcript:
                    self._turn.transcript.response(response, auxiliary=bool(data.get("purpose")))
                for key in ("gen_ai.provider.name", "gen_ai.response.model"):
                    if key in attributes:
                        self._turn.span.set_attribute(key, attributes[key])
            elif kind == "tool_executed" and (command := data.get("command")):
                # The tool can return normally even when the command failed.
                for key in ("exit_code", "duration_ms", "timed_out", "truncated"):
                    if type(value := command.get(key)) in (int, bool):
                        span.set_attribute(f"cipher.command.{key}", value)
                if command.get("timed_out") or command.get("exit_code") != 0:
                    default = "failed"
            elif kind == "tool_outcome":
                name = data["name"] if data["name"] in _TOOL_NAMES else "other"
                self._turn.tools[f"{name} {self._outcome_from(data, default)}"] += 1
                if tool_call_id and self._turn.transcript:
                    self._turn.transcript.tool_result(data["name"], tool_call_id, data["content"])

        span.set_attribute("cipher.end_sequence", event["sequence"])
        outcome = self._outcome_from(data, default)
        if data.get("type") == "CancelledError":
            outcome = "interrupted"
        self._set_outcome(span, outcome)
        if outcome == "failed":
            self._set_error_type(span, data.get("type"))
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

        if self._turn.transcript:
            if name == "Cipher answer":
                self._turn.transcript.answer = message["text"]
            elif kind == "steering_applied":
                self._turn.transcript.messages.append(text_message("user", message["text"]))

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
                **({"cipher.agent.attempt": self._attempt} if self._attempt else {}),
                _RUN_ID: self._run_id,
                "cipher.sequence": event["sequence"],
                "cipher.kind": event["kind"],
            },
        )

    def _tool_parent(self) -> trace.Span | None:
        return self._active.get("tool_action") or self._parent()

    def _parent(self) -> trace.Span | None:
        return self._turn.span if self._turn is not None else None

    def _interrupt_check(self, span: trace.Span) -> None:
        span.set_attribute("cipher.check.status", "interrupted")
        self._set_outcome(span, "interrupted")
        span.end()

    def _interrupt_steps(self) -> None:
        for span in self._checks.values():
            self._interrupt_check(span)
        self._checks.clear()
        if self._turn:
            for agent in reversed(self._turn.agents.values()):
                if agent.child:
                    agent.child._interrupt_steps()
                if agent.interval:
                    agent.interval.end()
                self._set_outcome(agent.span, "interrupted")
                agent.span.end()
            self._turn.agents.clear()
        for span in reversed(self._active.values()):
            self._set_outcome(span, "interrupted")
            span.end()
        self._active.clear()

    @staticmethod
    def _context(parent: trace.Span | None) -> Context | None:
        return trace.set_span_in_context(parent) if parent is not None else None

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
