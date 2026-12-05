"""Host one agent session over newline-delimited JSON on stdin and stdout."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import stat
import sys
from collections.abc import Sequence
from contextlib import nullcontext, suppress
from datetime import datetime
from pathlib import Path
from time import time_ns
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

from coding_agent.agent import AgentSession, ModelClient, ToolRegistry
from coding_agent.providers import ProviderConfigurationError, configured_model
from coding_agent.recording import Recording, recording_directory
from coding_agent.settings import load_settings
from coding_agent.telemetry import SessionTrace, configure_logfire
from coding_agent.tools import WorkspaceTools
from coding_agent.trace_payloads import payload_chunks


MAX_REQUEST_BYTES = 1_000_000
_TOOL_NAMES = frozenset({"read", "grep", "glob", "write", "edit", "bash"})


def _log(message: str, *, level: str = "INFO") -> None:
    with suppress(OSError):
        print(f"{datetime.now():%H:%M:%S} {level} {message}", file=sys.stderr, flush=True)


def _log_event(event: dict[str, Any]) -> None:
    # Log the event metadata only. Payloads may contain workspace or provider data.
    kind = event["type"]
    if kind == "status":
        if event["phase"] == "model":
            _log("Model call started.")
        elif event["phase"] == "idle":
            _log("Worker ready.")
    elif kind in ("tool", "approval_required"):
        name = event["name"] if event["name"] in _TOOL_NAMES else "unrecognized"
        if kind == "approval_required":
            _log(f"Waiting for approval for {name}.")
        elif event["phase"] == "started":
            _log(f"Running {name}.")
        else:
            _log(f"Tool request ended for {name}.")
    elif kind == "approval_resolved":
        _log("Approval request resolved.")
    elif kind == "queued":
        label = "Steering" if event["kind"] == "steer" else "Prompt"
        _log(f"{label} queued ({event['count']} pending).")
    elif kind == "steering_applied":
        _log("Steering applied.")
    elif kind in ("error", "warning"):
        _log("Worker reported an error. See the transcript.", level="WARN")


def _emit(event: dict[str, Any]) -> None:
    line = json.dumps(event, ensure_ascii=False) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8", errors="backslashreplace"))
    sys.stdout.buffer.flush()
    _log_event(event)


def _error(message: str) -> None:
    _emit({"type": "error", "message": message})


async def _serve(
    model: ModelClient,
    tools: ToolRegistry,
    recording: Recording | None = None,
    trace: SessionTrace | None = None,
) -> int:
    sequence = 0

    def observe(kind: str, data: dict[str, Any]) -> None:
        nonlocal sequence, trace
        sequence += 1
        event = {"sequence": sequence, "kind": kind, "time_ns": time_ns(), "data": data}
        if recording is not None:
            recording.record(event)
        if trace is not None:
            try:
                trace.record(event)
            except Exception:
                trace = None
                _emit({"type": "warning", "message": "Logfire tracing failed. You can keep using Cipher."})

    session = AgentSession(model, tools, _emit, observe=observe if recording or trace else None)
    stdin = sys.stdin.buffer
    transport = None
    reader = None
    try:
        mode = os.fstat(stdin.fileno()).st_mode
        if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stdin.isatty():
            reader = asyncio.StreamReader(limit=MAX_REQUEST_BYTES)
            loop = asyncio.get_running_loop()
            transport, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), stdin
            )

        _emit({"type": "status", "phase": "idle"})
        while True:
            try:
                if reader is None:
                    line = await asyncio.to_thread(stdin.readline, MAX_REQUEST_BYTES + 2)
                else:
                    line = await reader.readline()
            except ValueError:
                _error("The input line exceeds the size limit.")
                return 1

            if not line:
                return 0
            if len(line) > MAX_REQUEST_BYTES + 1:
                _error("The input line exceeds the size limit.")
                return 1
            if not line.endswith(b"\n"):
                _error("The input ended during a JSON message.")
                return 1
            if not line.strip():
                continue

            try:
                request = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                request = None
            if not isinstance(request, dict):
                _error("Expected one UTF-8 JSON object per line.")
                continue
            await session.handle(request)
    finally:
        if transport is not None:
            transport.close()
        try:
            await session.close()
        finally:
            if recording is not None:
                recording.close()


class _DemoModel:
    """Make a few reproducible tool proposals without a provider connection."""

    async def request(
        self, messages: list[ModelMessage], tools: list[ToolDefinition]
    ) -> ModelResponse:
        request = messages[-1]
        assert isinstance(request, ModelRequest)
        part = request.parts[-1]

        if isinstance(part, ToolReturnPart):
            return ModelResponse([TextPart(f"Demo {part.outcome}: {part.content}")])

        assert isinstance(part, UserPromptPart) and isinstance(part.content, str)
        text = part.content
        if text == "wait":
            await asyncio.sleep(1)
            return ModelResponse([TextPart("Demo wait finished.")])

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
        return ModelResponse([TextPart(f"Demo: {text}")])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the coding agent JSON worker.")
    parser.add_argument("--workspace", type=Path, default=Path.cwd(), help="Workspace directory")
    parser.add_argument("--demo", action="store_true", help="Use a deterministic demo model")
    args = parser.parse_args(argv)

    mode = "demo" if args.demo else "live"
    _log(f"Worker starting ({mode} mode).")
    try:
        try:
            tools = WorkspaceTools(args.workspace)
        except (OSError, ValueError):
            _error("Choose an existing workspace directory.")
            return 1

        try:
            settings = load_settings()
            model = _DemoModel() if args.demo else configured_model(settings)
        except ProviderConfigurationError as error:
            _error(str(error))
            return 1
        except Exception as error:
            _error(f"The model could not be configured ({type(error).__name__}).")
            return 1

        try:
            recording = Recording(
                recording_directory(settings),
                lambda message: _emit({"type": "warning", "message": message}),
            )
            try:
                logfire = configure_logfire(settings)
            except Exception:
                logfire = None
                _emit({"type": "warning", "message": "Logfire could not start. You can keep using Cipher."})
            try:
                trace_context = (
                    SessionTrace(recording.session_id, payload_chunks=payload_chunks)
                    if logfire else nullcontext()
                )
                with trace_context as trace:
                    return asyncio.run(_serve(model, tools, recording, trace))
            finally:
                if logfire is not None:
                    try:
                        if not logfire.force_flush(timeout_millis=1500):
                            _log("Logfire did not finish exporting the session.", level="WARN")
                    except Exception:
                        _log("Logfire could not finish exporting the session.", level="WARN")
        except BrokenPipeError:
            return 1
        except KeyboardInterrupt:
            return 130
    finally:
        _log("Worker stopped.")


if __name__ == "__main__":
    raise SystemExit(main())
