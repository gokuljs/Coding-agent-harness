"""Build Logfire messages from model input, separately from the replay tape."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from opentelemetry import trace
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.instrumented import InstrumentationSettings

from .trace_payloads import _bounded_json, native_messages, payload_chunks
from .trace_screen import screen_transcript

_MESSAGE_PROJECTION = InstrumentationSettings(include_binary_content=False, version=6)


class ScreenedText(str):
    """Mark text that has passed whole-turn screening, including before splitting."""


def text_message(role: str, text: str) -> dict:
    return {"role": role, "parts": [{"type": "text", "content": text}]}


@dataclass
class Transcript:
    """One agent attempt. Only publish after screening the whole tree together."""

    prompt: str
    messages: list[dict] = field(default_factory=list)
    answer: str | None = None
    calls: list[dict] = field(default_factory=list)
    parents: list[tuple[trace.Span, int]] = field(default_factory=list)
    tools: dict[str, tuple[trace.Span, int]] = field(default_factory=dict)
    sandbox: list[tuple[trace.Span, int, dict]] = field(default_factory=list)
    _previous: list[dict] = field(default_factory=list)
    _ids: dict[str, str] = field(default_factory=dict)

    def tool_id(self, raw: str) -> str:
        # Provider IDs are arbitrary text. Use the same local ID in live
        # metadata and in the screened transcript, without changing model input.
        if raw not in self._ids:
            self._ids[raw] = uuid4().hex
        return self._ids[raw]

    def _project(self, messages: list[ModelMessage]) -> list[dict]:
        projected = _MESSAGE_PROJECTION.messages_to_otel_messages(messages)
        for message in projected:
            for part in message["parts"]:
                if part["type"] in ("tool_call", "tool_call_response") and part.get("id"):
                    part["id"] = self.tool_id(part["id"])
        return projected

    def request(self, span: trace.Span, timestamp: int, messages: list[ModelMessage], tools: list[dict]) -> None:
        projected = self._project(messages)
        # Store repeated history once. A retry can replace prior messages or
        # change the prepared instructions, so compare the actual input.
        common = 0
        for old, new in zip(self._previous, projected):
            if old != new:
                break
            common += 1
        self._previous = projected
        call: dict[str, Any] = {"input": projected[common:], "reused": common}
        if not self.calls or tools != self.calls[0].get("tools"):
            call["tools"] = tools
        self.calls.append(call)
        self.parents.append((span, timestamp))

    def response(self, response: ModelResponse, *, auxiliary: bool) -> None:
        messages = self._project([response])
        self.calls[-1]["output"] = messages
        if not auxiliary:
            self.messages.extend(messages)

    def tool_result(self, name: str, call_id: str, result: str) -> None:
        self.messages.append({"role": "tool", "parts": [{
            "type": "tool_call_response", "name": name, "id": call_id, "result": result,
        }]})

    def data(self) -> dict:
        return {"prompt": self.prompt, "messages": self.messages, "answer": self.answer, "calls": self.calls,
                "sandbox": [activity for _, _, activity in self.sandbox]}


def _publish_messages(tracer: trace.Tracer, parent: trace.Span, key: str, messages: list, timestamp: int | None) -> None:
    """Keep the native preview valid and split only oversized, screened messages."""
    parent.set_attribute(key, native_messages(messages))
    parts = payload_chunks(messages)
    if len(parts) <= 1:
        return
    for index, part in enumerate(parts, 1):
        span = tracer.start_span("Cipher transcript part", context=trace.set_span_in_context(parent),
                                 start_time=timestamp)
        try:
            span.set_attributes({"cipher.field": key, "cipher.part": index, "cipher.parts": len(parts),
                                 "cipher.transcript": ScreenedText(part)})
        finally:
            span.end(end_time=timestamp)


def _publish_tools(tracer: trace.Tracer, transcript: Transcript, messages: list[dict]) -> None:
    # Resolve the argument/result pair from the already screened messages.
    # A denied tool has an action span but no execution span.
    arguments = {}
    for message in messages:
        for part in message["parts"]:
            call_id = part.get("id")
            if part["type"] == "tool_call":
                arguments[call_id] = part.get("arguments", {})
            if part["type"] != "tool_call_response" or call_id not in transcript.tools:
                continue
            parent, timestamp = transcript.tools[call_id]
            detail = tracer.start_span("Tool input and result", context=trace.set_span_in_context(parent),
                                       start_time=timestamp)
            try:
                detail.set_attribute("gen_ai.tool.call.id", call_id)
                for key, value in (("arguments", arguments.get(call_id)), ("result", part.get("result"))):
                    encoded = _bounded_json(value, "[See the complete agent transcript.]")
                    detail.set_attribute(f"gen_ai.tool.call.{key}", ScreenedText(encoded))
            finally:
                detail.end(end_time=timestamp)


def _sandbox_parts(tracer, parent, timestamp, activity):
    parts = payload_chunks([activity])
    for index, part in enumerate(parts, 1):
        detail = tracer.start_span("Sandbox activity details", context=trace.set_span_in_context(parent),
                                   start_time=timestamp)
        try:
            detail.set_attributes({"cipher.sandbox.activity": ScreenedText(part),
                                   "cipher.part": index, "cipher.parts": len(parts)})
        finally:
            detail.end(end_time=timestamp)


def sandbox_activity(tracer, parent, timestamp, data, transcript: Transcript | None, credentials: set[str]):
    activity = {"label": data["label"], "text": data["text"]}
    if transcript is not None:
        # A later tool result may identify text already seen in the sandbox output.
        transcript.sandbox.append((parent, timestamp, activity))
        return
    # Guest shutdown can happen after the last turn has finished.
    try:
        screened = screen_transcript(activity, credentials=credentials)
    except Exception:
        parent.set_attribute("cipher.screening_failed", True)
        return
    _sandbox_parts(tracer, parent, timestamp, screened)


def publish(tracer: trace.Tracer, root: trace.Span, transcripts: list[tuple[trace.Span, Transcript]],
            *, credentials: set[str] | None = None) -> None:
    """Completed live steps are immutable. Attach screened detail to each original call."""
    try:
        screened = screen_transcript([item.data() for _, item in transcripts], credentials=credentials)
    except Exception:
        root.set_attribute("cipher.screening_failed", True)
        return
    for (agent, transcript), data in zip(transcripts, screened, strict=True):
        for (parent, timestamp), call in zip(transcript.parents, data["calls"], strict=True):
            detail = tracer.start_span("Model messages", context=trace.set_span_in_context(parent),
                                       start_time=timestamp)
            try:
                if call["reused"]:
                    detail.set_attribute("cipher.reused_messages", call["reused"])
                for direction in ("input", "output"):
                    if call.get(direction):
                        _publish_messages(tracer, detail, f"gen_ai.{direction}.messages", call[direction], timestamp)
                if call.get("tools"):
                    detail.set_attribute("gen_ai.tool.definitions", _bounded_json(call["tools"], []))
            finally:
                detail.end(end_time=timestamp)

        _publish_tools(tracer, transcript, data["messages"])
        for (parent, timestamp, _), activity in zip(transcript.sandbox, data["sandbox"], strict=True):
            _sandbox_parts(tracer, parent, timestamp, activity)

        # Specialist spans may already have ended when the last credential is identified.
        timestamp = transcript.parents[0][1] if transcript.parents else None
        target = agent if agent is root else tracer.start_span(
            "Agent transcript", context=trace.set_span_in_context(agent), start_time=timestamp,
        )
        try:
            prompt = text_message("user", data["prompt"])
            target.set_attribute("gen_ai.input.messages", native_messages([prompt]))
            history = [prompt, *data["messages"]]
            for call in data["calls"]:
                system = [p for m in call["input"] if m["role"] == "system" for p in m["parts"]]
                if system:
                    target.set_attribute("gen_ai.system_instructions", _bounded_json(system, []))
                    break
            if data["answer"] is not None:
                answer = text_message("assistant", data["answer"])
                output = native_messages([answer])
                target.set_attribute("gen_ai.output.messages", output)
                target.set_attribute("final_result", ScreenedText(json.loads(output)[0]["parts"][0]["content"]))
                if history[-1]["role"] != "assistant" or history[-1]["parts"] != answer["parts"]:
                    history.append(answer)
            _publish_messages(tracer, target, "pydantic_ai.all_messages", history, timestamp)
        finally:
            if target is not root:
                target.end(end_time=timestamp)
