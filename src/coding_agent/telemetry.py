"""Publish an ordered Cipher session trace through Logfire."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from opentelemetry import trace

if TYPE_CHECKING:
    from types import TracebackType

    from logfire import Logfire, ScrubMatch


_RUN_ID = "cipher.run_id"
_PAYLOAD_TEXT = "cipher.payload.text"
_TOOL_NAMES = frozenset({"read", "grep", "glob", "write", "edit", "bash"})
_OUTCOMES = frozenset({"approved", "completed", "denied", "failed", "interrupted", "steered", "success"})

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
    "prompt": "Cipher prompt received",
    "steer": "Cipher steering received",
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


class SessionTrace:
    def __init__(
        self,
        session_id: str,
        *,
        payload_chunks: Callable[[dict[str, Any]], Sequence[str]] | None = None,
    ) -> None:
        self._tracer = trace.get_tracer("cipher")
        self._session_id = session_id
        self._payload_chunks = payload_chunks
        self._active: dict[str, trace.Span] = {}
        self._end_sequence = 0
        self._outcome = "completed"

    def __enter__(self) -> SessionTrace:
        self._root = self._tracer.start_span("Cipher session", attributes={_RUN_ID: self._session_id})
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        for span in reversed(self._active.values()):
            self._set_outcome(span, "interrupted")
            span.end()
        if exc_type is not None and issubclass(exc_type, Exception):
            self._outcome = "failed"
        elif exc_type is not None or self._active:
            self._outcome = "interrupted"
        self._active.clear()
        self._root.set_attribute("cipher.end_sequence", self._end_sequence)
        self._set_outcome(self._root, self._outcome)
        self._root.end()

    def record(self, event: dict[str, Any]) -> None:
        kind = event["kind"]
        data = event["data"]
        self._end_sequence = event["sequence"]
        if kind in _START:
            parent = self._active.get("tool_action", self._root)
            span = self._span(_START[kind], event, parent)
            self._active[kind] = span
            tool = data.get("name") or data.get("tool_name")
            if isinstance(tool, str) and tool in _TOOL_NAMES:
                span.set_attribute("cipher.tool", tool)
            self._record_payload(span, event)
        elif kind in _END:
            start, default = _END[kind]
            span = self._active.pop(start, None)
            if span is None:
                span = self._span(_START[start], event, self._root)
            self._record_payload(span, event)
            span.set_attribute("cipher.end_sequence", event["sequence"])
            outcome = self._outcome_from(data, default)
            if data.get("type") == "CancelledError":
                outcome = "interrupted"
            self._set_outcome(span, outcome)
            span.end(end_time=event["time_ns"])
        elif kind == "approval_decision":
            span = self._span("Cipher approval decision", event, self._root)
            decision = data.get("decision")
            if decision in ("approved", "denied", "steered"):
                span.set_attribute("cipher.outcome", decision)
            self._record_payload(span, event)
            span.end(end_time=event["time_ns"])
        elif kind == "session_close":
            self._outcome = self._outcome_from(data, self._outcome)
        elif kind in ("input", "output"):
            self._record_protocol_event(event)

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

        span = self._span(name, event, self._root)
        if name == "Cipher error":
            span.set_status(trace.StatusCode.ERROR)
            self._outcome = "failed"
        elif kind == "approval" and isinstance(message.get("approved"), bool):
            span.set_attribute("cipher.approved", message["approved"])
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

    def _span(self, name: str, event: dict[str, Any], parent: trace.Span) -> trace.Span:
        return self._tracer.start_span(
            name,
            context=trace.set_span_in_context(parent),
            start_time=event["time_ns"],
            attributes={
                _RUN_ID: self._session_id,
                "cipher.sequence": event["sequence"],
                "cipher.kind": event["kind"],
            },
        )

    @staticmethod
    def _outcome_from(data: dict[str, Any], default: str) -> str:
        value = data.get("outcome")
        return value if isinstance(value, str) and value in _OUTCOMES else default

    @staticmethod
    def _set_outcome(span: trace.Span, outcome: str) -> None:
        span.set_attribute("cipher.outcome", outcome)
        if outcome == "failed":
            span.set_status(trace.StatusCode.ERROR)
