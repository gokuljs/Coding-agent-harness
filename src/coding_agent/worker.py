"""Host one agent session over newline-delimited JSON on stdin and stdout."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from coding_agent import session_store
from coding_agent.agent import AgentSession, ModelClient, ToolRegistry
from coding_agent.context.limits import ModelLimits
from coding_agent.context.project import ProjectContext
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.providers.review import ReviewProvider
from coding_agent.feedback.state import CheckResult, Run
from coding_agent.merge_queue import MergeQueue
from coding_agent.microvm import MicroVMTools, RemoteError
from coding_agent.providers import ProviderConfigurationError, configured_model
from coding_agent.recording import Recording, recording_directory
from coding_agent.sandbox_status import monitor_sandboxes
from coding_agent.sessions import SessionError, list_sessions, open_session
from coding_agent.settings import load_settings
from coding_agent.telemetry import Invocation, SessionTrace, configure_logfire
from coding_agent.tools import WorkspaceTools
from coding_agent.trace_payloads import _mask_text
from coding_agent.workspace_identity import identity


MAX_REQUEST_BYTES = 1_000_000
_TOOL_NAMES = frozenset({"read", "grep", "glob", "write", "edit", "bash", "verification"})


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
def _open_session_trace(session_id: str, settings: dict[str, str], *, emit=None,
                        invocation=None) -> Iterator[SessionTrace | None]:
    try:
        context = SessionTrace(
            session_id, requested_model=settings.get("CODING_AGENT_MODEL"),
            share_messages=True, invocation=invocation, settings=settings,
        )
        trace = context.__enter__()
    except Exception:
        (emit or _emit)({"type": "warning", "message": "Logfire tracing failed. You can keep using Cipher."})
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


@contextmanager
def session_trace(session_id, settings, emit, invocation):
    try:
        logfire = configure_logfire(settings)
    except Exception:
        logfire = None
        emit({"type": "warning", "message": "Logfire could not start. You can keep using Cipher."})
    try:
        trace_context = (
            _open_session_trace(session_id, settings, emit=emit, invocation=invocation)
            if logfire else nullcontext()
        )
        with trace_context as trace:
            yield trace
    finally:
        if logfire is not None:
            try:
                if not logfire.force_flush(timeout_millis=1500):
                    emit({"type": "warning", "message": "Logfire did not finish exporting the session."})
            except Exception:
                emit({"type": "warning", "message": "Logfire could not finish exporting the session."})


def configured_tools(workspace, execution, settings, activity) -> ToolRegistry:
    # A project .env cannot approve extra models or public destinations.
    for key in ("CIPHER_RESEARCH_HOSTS", "CIPHER_AGENT_MODELS"):
        settings[key] = os.environ.get(key, "")
    tools: ToolRegistry
    if execution == "microvm":
        tools = MicroVMTools.configured(workspace, settings, activity=activity)
    else:
        tools = WorkspaceTools(workspace)
        if os.environ.get("CIPHER_SOCRATICODE_ROOT"):
            # A checkout's .env must never choose an executable.
            from coding_agent.socraticode import configure

            tools = configure(tools, os.environ)
    return tools


async def _serve(
    model: ModelClient,
    tools: ToolRegistry,
    recording: Recording | None = None,
    trace: SessionTrace | None = None,
    settings: dict[str, str] | None = None,
    saved=None,
) -> int:
    with monitor_sandboxes(_emit):
        return await _run_session(model, tools, recording, trace, settings, saved)


def create_session(model, tools, emit, *, recording=None, trace=None, activity=None, unattended=False) -> AgentSession:
    """Build the same agent and verification providers for either interface."""
    remote = tools if isinstance(tools, MicroVMTools) else None
    limits = getattr(model, "limits", ModelLimits())
    feedback = FeedbackEngine(tools.root, "microvm" if remote else "local")
    if recording is not None and remote is None:
        active = recording.path.with_suffix(".partial").resolve()
        if active.is_relative_to(feedback.root):
            feedback.recording_path = str(active.relative_to(feedback.root))

    def report_check(run: Run, result: CheckResult) -> None:
        # The terminal keeps one status row. A later successful check must
        # not replace an unresolved failure or a missing required check.
        if result.status == "passed":
            unresolved = {"failed", "unknown", "denied", "cancelled", "unavailable", "skipped"}
            for check, current in feedback.state.results.items():
                if check.required and current.status in unresolved:
                    run, result = feedback.state.runs[check], current
                    if current.status == "failed":
                        break
        # Terminal-only progress excludes raw output, filenames and command arguments.
        emit({
            "type": "verification", "name": run.check.name.partition(":")[0][:32],
            "status": result.status, "duration_ms": result.duration_ms,
            "existing": len(feedback.comparison(run.check).existing) if run.check in feedback.state.results else 0,
            "repairs": feedback.repair_attempts,
        })

    feedback.on_result = report_check

    def report_activity(label, text):
        if activity:
            activity(label, text)
        session._trace(lambda t: t.observe("sandbox_activity", {"label": label, "text": text}))

    session = AgentSession(
        model, tools, emit, unattended=unattended, observe=recording.observe if recording is not None else None,
        telemetry=trace,
        limits=limits, project=ProjectContext(tools.root, limits), feedback=feedback,
        approval_timeout=900 if remote is not None else None,
        on_approval_expired=remote.close if remote is not None else None,
        sandbox_activity=report_activity if remote is not None else None,
        review_patch=remote.review_patch if remote is not None else None,
    )
    if remote is not None:
        remote.activity = report_activity
        if not unattended:
            remote.request_upload = session._request_approval
    session.configure_verification(remote)
    feedback.providers.append(ReviewProvider(
        feedback.root, original_upload=(lambda: remote.original_upload) if remote else None,
    ))
    return session


def _stop_tracing(session):
    # A new destination can only be selected for a new worker. Never transfer
    # queued prompts or a running specialist to another Logfire project.
    session._trace(lambda t: t.stop())
    session._telemetry = None
    for child in getattr(session._supervisor, "sessions", {}).values():
        child._telemetry = None


def _startup_prompt(session, saved, merges, request):
    """A successful pipe write alone does not tell the TUI whether to clear its draft."""
    request_id = request["request_id"]
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
        _error("Invalid prompt request ID.")
        return
    try:
        if not saved:
            raise SessionError("The conversation is unavailable.")
        if merges and merges.task:
            raise SessionError("Merge in progress. Wait or use /cancel, then retry.")
        saved.set_busy(True)
        try:
            folder = saved.data.original_workspace or saved.data.workspace
            expected = saved.data.original_workspace_identity or saved.data.identity
            if (identity(folder) != expected or folder.resolve() != folder
                    or ("workspace_identity" in request and request["workspace_identity"] != list(map(str, expected)))):
                raise SessionError("The selected folder changed. Reopen it before sending.")
            error = session.queue_prompt(request, lambda text: session_store.claim_prompt(saved.id, request_id, text))
        finally:
            if session._task is None and not session._command:
                saved.set_busy(False)
    except SessionError as exc:
        error = str(exc)
    except (OSError, sqlite3.Error, UnicodeError):
        error = "Could not confirm the workspace or save the prompt receipt."
    if error:
        _emit({"type": "prompt_rejected", "request_id": request_id, "message": error})
    else:
        _emit({"type": "prompt_accepted", "request_id": request_id})


async def _run_session(model, tools, recording, trace, settings, saved) -> int:
    remote = tools if isinstance(tools, MicroVMTools) else None
    ready = False

    def checkpoint():
        if ready and saved:
            try:
                saved.save(session)
            except (OSError, ValueError, TypeError):
                _emit({"type": "warning", "message": "Could not save this session for resume."})

    preview = None

    async def preview_changes():
        from .session_diff import changes, patch_preview
        try:
            if session.proposal:
                data = await asyncio.to_thread(patch_preview, session.proposal.files)
            else:
                data = await asyncio.to_thread(changes, saved.data.model_copy(deep=True))
        except (ValueError, OSError, RuntimeError):
            data = {"files": [], "truncated": False, "error": True}
        _emit({"type": "changes", **data})

    def publication(turn, state, changes, verified):
        if changes:
            saved.record_publication(changes, verified)
        _emit({"type": "publication", "turn": turn, "state": state,
               "verified": verified, "files": len(changes)})

    def receive(event):
        idle = event.get("type") == "status" and event["phase"] == "idle"
        if idle:
            checkpoint()
            if saved:
                saved.set_busy(False)
        _emit(event)
        if idle and merges:
            merges.idle()

    session = create_session(model, tools, receive, recording=recording, trace=trace, activity=_sandbox_activity)
    merges = MergeQueue(session, saved, settings, _emit, checkpoint) if saved else None
    stdin = sys.stdin.buffer
    transport = None
    reader = None
    try:
        try:
            session.enable_supervision(settings or {})
            if saved:
                session.on_publication = publication
                saved.data.restore(session)
                session.restore_proposal(saved.id, before_proposal=saved.ensure_started)
                ready = True
                original = getattr(saved.data, "original_workspace", None)
                title = getattr(saved.data, "title", None)
                _emit({"type": "session_opened", "id": saved.id,
                       "workspace": str(saved.data.workspace), "model": saved.data.model,
                       **({"title": title} if title else {}),
                       **({"original_workspace": str(original)} if original else {})})
                session._supervisor.usage()
                if session.proposal:
                    publication(0, "review", (), False)
                    _emit({"type": "warning", "message": "Saved changes await review. Ctrl+G to inspect, /apply to review."})
                for message in saved.data.transcript():
                    _emit(message)
        except ValueError as error:
            _error(str(error))
            return 1
        mode = os.fstat(stdin.fileno()).st_mode
        if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stdin.isatty():
            reader = asyncio.StreamReader(limit=MAX_REQUEST_BYTES)
            loop = asyncio.get_running_loop()
            transport, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), stdin
            )

        if saved:
            saved.set_busy(False)
        session.show_context(startup=True)
        _emit({"type": "status", "phase": "idle"})
        if merges:
            merges.idle()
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
            if request.get("type") == "bind_model":
                from .switching import reviewed_destination

                if not reviewed_destination(settings or {}, request):
                    _error("Model settings changed before this chat opened. Review the destination in /model.")
                    return 1
                continue
            if request.get("type") == "tracing_changed":
                _stop_tracing(session)
                if request.get("enabled") is True:
                    _emit({"type": "warning", "message": "Tracing starts in new chats. This chat stays local."})
                continue
            if request.get("type") == "prompt" and "request_id" in request:
                _startup_prompt(session, saved, merges, request)
                continue
            if merges and request.get("type") != "changes" and await merges.handle(request):
                continue
            if request.get("type") == "switch_model":
                from .switching import switch_model

                if request.get("choice") == "fresh":
                    session._trace(lambda t: t.observe("model_switch", {
                        "choice": "fresh", "model": request.get("model"), "provider": request.get("provider"),
                    }))
                    continue
                try:
                    switch_model(session, saved, settings, request)
                except ValueError as error:
                    _error(str(error))
                else:
                    _emit({"type": "message", "role": "assistant",
                           "text": f"Continuing this chat on {saved.data.model}."})
                continue
            if saved and request.get("type") == "changes":
                if preview is None or preview.done():
                    preview = asyncio.create_task(preview_changes())
                continue
            if saved and request.get("type") in ("prompt", "command", "apply_patch"):
                try:
                    saved.set_busy(True)
                except SessionError as error:
                    _error(str(error))
                    continue
            await session.handle(request)
            if saved and session._task is None and not session._command:
                saved.set_busy(False)
    finally:
        if merges:
            await merges.close()
        if preview is not None:
            preview.cancel()
            with suppress(asyncio.CancelledError):
                await preview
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
            checkpoint()


def main(argv: Sequence[str] | None = None) -> int:
    execution_modes = ("local", "microvm")
    parser = argparse.ArgumentParser(description="Run the coding agent JSON worker.")
    parser.add_argument("--list-sessions", action="store_true", help="List private session summaries")
    parser.add_argument("--include-titles", action="store_true", help="Include local chat titles for this workspace")
    parser.add_argument("--workspace", type=Path, help="Workspace directory")
    parser.add_argument("--resume", help="Continue a local Cipher session")
    parser.add_argument("--execution", choices=execution_modes, help="Override CIPHER_EXECUTION (default: local)")
    args = parser.parse_args(argv)
    if args.include_titles and not (args.list_sessions and args.workspace):
        parser.error("--include-titles requires --list-sessions and --workspace")

    _log("Worker starting.")
    try:
        try:
            settings = load_settings()
        except Exception as error:
            _error(f"The settings could not be loaded ({type(error).__name__}).")
            return 1

        try:
            if args.list_sessions:
                _emit({"type": "sessions", "items": list_sessions(args.workspace, include_titles=args.include_titles)})
                return 0
            with open_session(settings, resume=args.resume, workspace=args.workspace,
                              execution=args.execution, isolated=True) as saved:
                return _start_interactive(settings, saved)
        except SessionError as error:
            _error(str(error))
            return 1
        except OSError:
            _error("Could not open local session storage.")
            return 1
    except BrokenPipeError:
        return 1
    finally:
        _log("Worker stopped.")


def _start_interactive(settings, saved):
    execution = saved.data.execution
    _emit({"type": "execution_mode", "mode": execution})
    try:
        tools = configured_tools(saved.data.workspace, execution, settings, _sandbox_activity)
        if isinstance(tools, MicroVMTools):
            tools.original_workspace = saved.data.original_workspace or saved.data.workspace
    except OSError:
        _error("Choose an existing workspace directory.")
        return 1
    except ValueError as error:
        _error(str(error) if execution == "microvm" else "Choose an existing workspace directory.")
        return 1

    try:
        model = configured_model(settings)
    except ProviderConfigurationError as error:
        _error(str(error))
        return 1
    except Exception as error:
        _error(f"The model could not be configured ({type(error).__name__}).")
        return 1

    try:
        recording = None if execution == "microvm" else Recording(
            recording_directory(settings),
            lambda message: _emit({"type": "warning", "message": message}),
        )
        run_id = recording.session_id if recording else uuid4().hex
        invocation = Invocation(run_id, "tui", execution, bool(saved.data.messages))
        with session_trace(saved.id, settings, _emit, invocation) as trace:
            return asyncio.run(_serve(model, tools, recording, trace, settings, saved))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
