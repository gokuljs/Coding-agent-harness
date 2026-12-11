"""Host one agent session over newline-delimited JSON on stdin and stdout."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime
from pathlib import Path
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
from coding_agent.microvm import MicroVMTools, RemoteError
from coding_agent.providers import ProviderConfigurationError, configured_model
from coding_agent.recording import Recording, recording_directory
from coding_agent.settings import load_settings
from coding_agent.telemetry import SessionTrace, configure_logfire
from coding_agent.tools import WorkspaceTools
from coding_agent.trace_payloads import _mask_text, payload_chunks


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


def _sandbox_activity(label: str, text: str) -> None:
    masked = _mask_text(text)
    if len(masked) > 15000:
        masked = masked[:15000] + "\n[Activity truncated]"
    _emit({"type": "sandbox_activity", "label": label, "text": masked})


def _error(message: str) -> None:
    _emit({"type": "error", "message": message})


@contextmanager
def _open_session_trace(session_id: str, requested_model: str | None) -> Iterator[SessionTrace | None]:
    try:
        context = SessionTrace(session_id, payload_chunks=payload_chunks, requested_model=requested_model)
        trace = context.__enter__()
    except Exception:
        _emit({"type": "warning", "message": "Logfire tracing failed. You can keep using Cipher."})
        trace = None
    if trace is None:
        yield None
        return

    error = None
    try:
        yield trace
    except BaseException as caught:
        error = caught
        raise
    finally:
        try:
            if error is None:
                context.__exit__(None, None, None)
            else:
                context.__exit__(type(error), error, error.__traceback__)
        except Exception:
            _log("Logfire could not finish tracing the session.", level="WARN")


async def _serve(
    model: ModelClient,
    tools: ToolRegistry,
    recording: Recording | None = None,
    trace: SessionTrace | None = None,
) -> int:
    remote = tools if isinstance(tools, MicroVMTools) else None
    session = AgentSession(
        model, tools, _emit, observe=recording.observe if recording is not None else None, telemetry=trace,
        approval_timeout=900 if remote is not None else None,
        on_approval_expired=remote.close if remote is not None else None,
        sandbox_activity=_sandbox_activity if remote is not None else None,
        review_patch=remote.review_patch if remote is not None else None,
    )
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
            if remote is not None:
                try:
                    await remote.close()
                except RemoteError:
                    _log("Could not confirm sandbox shutdown; AWS cleanup is configured.", level="WARN")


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
    execution_modes = ("local", "microvm")
    parser = argparse.ArgumentParser(description="Run the coding agent JSON worker.")
    parser.add_argument("--workspace", type=Path, default=Path.cwd(), help="Workspace directory")
    parser.add_argument("--execution", choices=execution_modes, help="Override CIPHER_EXECUTION (default: local)")
    parser.add_argument("--demo", action="store_true", help="Use a deterministic demo model")
    args = parser.parse_args(argv)

    mode = "demo" if args.demo else "live"
    _log(f"Worker starting ({mode} mode).")
    try:
        try:
            settings = load_settings()
        except Exception as error:
            _error(f"The settings could not be loaded ({type(error).__name__}).")
            return 1

        execution = args.execution if args.execution is not None else settings.get("CIPHER_EXECUTION", "local")
        if execution not in execution_modes:
            _error("CIPHER_EXECUTION must be local or microvm.")
            return 1
        _emit({"type": "execution_mode", "mode": execution})
        try:
            tools: ToolRegistry
            if execution == "microvm":
                tools = MicroVMTools.configured(args.workspace, settings, activity=_sandbox_activity)
            else:
                tools = WorkspaceTools(args.workspace)
        except OSError:
            _error("Choose an existing workspace directory.")
            return 1
        except ValueError as error:
            _error(str(error) if execution == "microvm" else "Choose an existing workspace directory.")
            return 1

        try:
            model = _DemoModel() if args.demo else configured_model(settings)
        except ProviderConfigurationError as error:
            _error(str(error))
            return 1
        except Exception as error:
            _error(f"The model could not be configured ({type(error).__name__}).")
            return 1

        if execution == "microvm":
            return asyncio.run(_serve(model, tools))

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
                    _open_session_trace(recording.session_id, None if args.demo else settings.get("CODING_AGENT_MODEL"))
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
        except KeyboardInterrupt:
            return 130
    except BrokenPipeError:
        return 1
    finally:
        _log("Worker stopped.")


if __name__ == "__main__":
    raise SystemExit(main())
