"""Run the agent independently of the model provider and terminal transport."""

from __future__ import annotations

import asyncio
import json
import inspect
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from time import monotonic_ns
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelRequestPart,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.tools import ToolDefinition

from coding_agent.context import PreparedRequest, prepare_request
from coding_agent.context.compaction import (
    SUMMARY_PROMPT, parse_summary, summary_candidates, threshold, trim_results,
)
from coding_agent.context.limits import ModelLimits
from coding_agent.context.maintenance import ModelClient, generate, transcript
from coding_agent.context.privacy import private_event
from coding_agent.context.project import PROJECT_TOOLS, ProjectContext
from coding_agent.context.recovery import RecordedOverflow, overflow, shorten
from coding_agent.context.usage import TokenMeter
from coding_agent.destructive import destructive_git
from coding_agent.feedback.changes import Snapshot
from coding_agent.feedback.configuration import load_settings as feedback_settings
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.formatting import summary as feedback_summary, with_feedback
from coding_agent.feedback.inspection import inspect_feedback
from coding_agent.feedback.permissions import TrustStore, VerificationCommand
from coding_agent.feedback.providers.lsp import LANGUAGE_TOOL
from coding_agent.feedback.session import VerificationSession
from coding_agent.feedback.state import CheckResult, Run
from coding_agent.feedback.verification import Verdict, assess
from coding_agent.local_actions import ActionBlocked, LocalActions
from coding_agent.local_services import LocalServices
from coding_agent.microvm import IsolationUnavailable
from coding_agent.microvm_policy import ISOLATION_REQUIRED
from coding_agent import recovery, session_store
from coding_agent.prompt_workspace import PendingPatch, PromptWorkspace, review_reason
from coding_agent.recording import serialize_model_request, serialize_model_response
from coding_agent.spending import BudgetExceeded
from coding_agent.supervisor import Supervisor
from coding_agent.tools import CommandResult, ToolArgumentError, WorkspaceTools
from coding_agent.tools import PreparedTool as LocalTool
from coding_agent.trace_payloads import contains_credentials


class InputLimitExceeded(ValueError):
    """The next input would exceed the configured model budget."""


class PreparedTool(Protocol):
    @property
    def approval(self) -> str | None: ...

    async def execute(self) -> str: ...


class ToolRegistry(Protocol):
    @property
    def definitions(self) -> list[ToolDefinition]: ...

    async def prepare(
        self, name: str, arguments: dict[str, Any]
    ) -> PreparedTool: ...


class ReviewedPatch(Protocol):
    snapshot: list[dict]

    @property
    def file_count(self) -> int: ...

    @property
    def preview(self) -> str: ...

    async def apply(self) -> None: ...


class AgentTelemetry(Protocol):
    share_messages: bool

    def specialist(self, task: str, prompt: str, model: str | None) -> "AgentTelemetry | None": ...

    def queue_prompt(self) -> None: ...

    def cancel_queued(self) -> None: ...

    def start_turn(self, prompt: str) -> None: ...

    def finish_turn(self, outcome: str, error_type: str | None = None) -> None: ...

    def observe(
        self, kind: str, data: dict[str, Any], *, tool_call_id: str | None = None,
    ) -> None: ...


SYSTEM_PROMPTS = {
    "current": (
        "you are a cipher A terminal coding agent  a terminal coding agent that helps a developer in their working "
        "directory. You are concise and precise: answer directly, prefer running the work "
        "over describing it, and never invent file contents or command output you have not "
        "seen. When you do not have a tool for something yet, say so plainly rather than "
        "pretending."
    ),
    "v1": (
        "You are a coding agent working in the user's selected workspace. Inspect relevant files before editing. "
        "Prefer the dedicated file and search tools for workspace operations. Use Bash for development commands "
        "such as running tests. Respect declined actions and use tool results to report what you changed and verified."
    ),
}
_STEERED = "Skipped because the user steered the run before this tool started."
ToolOutcome = Literal["success", "failed", "denied", "interrupted"]
ApprovalDecision = Literal["approved", "denied", "steered", "expired", "cancelled"]
StageKind = Literal["model", "tool", "approval"]
StageOutcome = Literal["completed", "failed", "approved", "denied", "interrupted"]
TurnOutcome = Literal["completed", "failed", "interrupted"]

_BLOCKED = ToolDefinition(
    name="report_blocker",
    description="Stop the task when essential information or access is missing. Explain what is needed.",
    parameters_json_schema={
        "type": "object", "properties": {"reason": {"type": "string"}},
        "required": ["reason"], "additionalProperties": False,
    },
)


@dataclass
class TurnResult:
    outcome: TurnOutcome = "failed"
    error_type: str | None = None
    message: str = ""
    verification: str = "not_required"
    files_modified: int = 0
    applied_files: tuple[str, ...] = ()


@dataclass
class _Stage:
    outcome: StageOutcome = "completed"


class AgentSession:
    def __init__(
        self,
        model: ModelClient,
        tools: ToolRegistry,
        emit: Callable[[dict[str, Any]], None],
        *,
        project: ProjectContext | None = None,
        trust: TrustStore | None = None,
        feedback: FeedbackEngine | None = None,
        limits: ModelLimits | None = None,
        max_model_calls: int = 40,
        observe: Callable[[str, dict[str, Any]], None] | None = None,
        telemetry: AgentTelemetry | None = None,
        approval_timeout: float | None = None,
        on_approval_expired: Callable[[], Awaitable[None]] | None = None,
        sandbox_activity: Callable[[str, str], None] | None = None,
        review_patch: Callable[[], Awaitable[ReviewedPatch | None]] | None = None,
        unattended: bool = False,
    ) -> None:
        self.unattended = unattended
        self.on_publication = None
        self._verified_guest = None
        self._blocker: ActionBlocked | BudgetExceeded | None = None
        self._project = project
        self.trust = trust or TrustStore()
        self.feedback = feedback
        self.verification: VerificationSession | None = None
        self._verification_prompt = False
        self._trust_requested = False
        self._private_tools = any(t.name == "codebase_status" for t in tools.definitions)
        self._private = self._private_tools or bool(project and project.private)
        self._meter = TokenMeter(limits) if limits else None
        self._model = model
        self._tools = tools
        local = getattr(tools, "tools", tools)
        self._local = LocalActions(local, self._review_changes) if isinstance(local, WorkspaceTools) else None
        self._services = LocalServices(local.root, dependencies=self._local.dependencies) if self._local else None
        self._running_servers: set[str] = set()
        self._keep_servers: set[str] = set()
        self._reviewing_changes = False
        self._send = emit
        self._max_model_calls = max_model_calls
        self._observe = observe
        self._telemetry = telemetry
        if feedback and telemetry:
            report = feedback.on_result

            def report_check(run: Run, result: CheckResult) -> None:
                if report:
                    report(run, result)
                self._trace(lambda t: t.observe("check_result", self._check_metrics(feedback, run, result)))

            feedback.on_result = report_check
        self._approval_timeout = approval_timeout
        self._on_approval_expired = on_approval_expired
        self._sandbox_activity = sandbox_activity
        self._turn_id = 0
        self._review_patch = review_patch
        self._workspace: PromptWorkspace | None = None
        self._pending_patch: PendingPatch | None = None
        self.saved_id: str | None = None
        self.local_snapshot = None
        self.proposal: recovery.Proposal | None = None
        self._specialist = False
        self._supervisor: Supervisor | None = None
        self._assignment = None
        self._owner = self
        self._approval_lock = asyncio.Lock()
        self._requester = self
        self._denials: list[str] = []
        self._argument_errors: dict[str, str] = {}
        self._reviewing_patch = False
        self._history: list[ModelMessage] = [
            ModelRequest(parts=[SystemPromptPart(SYSTEM_PROMPTS["current"])])
        ]
        self._prompts: deque[str] = deque()
        self._steering: deque[str] = deque()
        self._task: asyncio.Task[None] | None = None
        self._active_prompt: asyncio.Task | None = None
        self._approval: tuple[str, asyncio.Future[ApprovalDecision]] | None = None
        self._allow_all = False
        self._approve_all = False
        self._approval_revision = 0
        self._in_turn = False
        self._closed = False
        self._command: str | None = None
        self._notify_pending = False
        self._pending_count = 0
        self._history_change: str | None = None
        self._fresh_results = False
        self.result = TurnResult()

    async def run_prompt(self, text: str) -> TurnResult:
        """Run a single prompt through the normal queue and wait for cleanup."""
        if self._closed or self._task is not None or self._command:
            raise RuntimeError("A single prompt requires an idle session.")
        if not text.strip():
            raise ValueError("Enter a nonempty prompt.")
        await self.handle({"type": "prompt", "text": text})
        await self._task
        return self.result

    def enable_supervision(self, settings: dict[str, str], *, roles=None):
        if self._supervisor or not self.verification:
            raise RuntimeError("Enable supervision once, after configuring verification.")
        self._supervisor = Supervisor(self, settings, roles)

    def _prepare(self, history: list[ModelMessage] | None = None) -> PreparedRequest:
        history = self._history if history is None else history
        tools = self._tools.definitions
        if self.verification:
            tools = [*tools, LANGUAGE_TOOL]
        if self._project:
            tools = [*tools, *PROJECT_TOOLS]
        sections = self._project.sections() if self._project else ()
        if self._supervisor:
            tools, guide = self._supervisor.context(self, tools)
            sections = (*sections, ("instructions", guide))
        if self._owner.unattended:
            guide = ("Run unattended. Make reasonable assumptions and never ask for input. "
                     "Work inside the selected sandbox. The host Git repository is unavailable. ")
            if not self._specialist:
                tools = [*tools, _BLOCKED]
                guide += "If you cannot finish, call report_blocker with a concrete reason."
            sections = (*sections, ("instructions", guide))
        request = prepare_request(history, tools, sections=sections)
        if self.feedback:
            report = feedback_summary(self.feedback)
            if report:
                self._private = True
                return with_feedback(request, report)
        return request

    def show_context(self, *, startup: bool = False) -> None:
        if self._meter:
            self._send(self._meter.snapshot(self._prepare()))
            if startup and self._meter.limits.input_limit is None:
                self._send({"type": "warning", "message": (
                    "Context limit unknown. Use /compact or set CIPHER_CONTEXT_WINDOW. "
                    "Cipher will try to recover if the provider rejects a long request."
                )})

    async def handle(self, message: dict[str, Any]) -> None:
        if self._closed:
            return

        if message.get("type") == "prepare_workspace_switch":
            if self._approval:
                reason = "Finish the current review before switching folders."
            elif self._task is not None or self._command:
                reason = "Wait for the current task to finish before switching folders."
            elif self._project and self._project.memory.pending_count:
                reason = "Review pending suggestions with /memory before switching folders."
            else:
                self._send({"type": "workspace_switch_ready"})
                return
            self._send({"type": "workspace_switch_blocked", "message": reason})
            return
        if message.get("type") == "keep_service":
            name = message.get("name")
            if (not self._in_turn or not isinstance(name, str) or name not in self._running_servers
                    or (self._services and not self._services.keep(name))):
                self._error("Choose a running service from this task.")
                return
            self._keep_servers.add(name)
            self._send({"type": "warning", "message": f"Keeping {name} running until stopped or Cipher exits."})
            return
        if message.get("type") == "approvals_off":
            self._record("input", {"message": message})
            if self._approve_all:
                self._set_approval_state(False)
            else:
                self._send({"type": "warning", "message": "Approve all is already off."})
            return
        if message.get("type") == "cancel_verification":
            if not self.feedback or not await self.feedback.cancel():
                self._send({"type": "warning", "message": "No verification checks are running."})
            return
        if message.get("type") == "command":
            self._start_command(message.get("name"), message.get("argument", ""))
            return
        if message.get("type") == "prompt":
            if error := self.queue_prompt(message):
                self._error(error)
            return
        if self._command and message.get("type") != "approval":
            self._send({"type": "error", "message": "Finish the current command before sending a message."})
            return
        if message.get("type") == "steer" and "task_id" in message:
            self._private = True
        self._record("input", {"message": message})
        kind = message.get("type")
        if kind == "cancel_prompt":
            if self._active_prompt and not self._active_prompt.done():
                if not self._active_prompt.cancelling():
                    self._active_prompt.cancel()
            elif self._prompts and not self._command and not self._reviewing_patch:
                self._prompts.popleft()
                self._trace(lambda t: t.cancel_queued())
                self._message("assistant", "Prompt cancelled.")
            else:
                self._error("There is no active prompt.")
            return
        if kind == "approval":
            self._accept_approval(message)
            return
        if kind == "apply_patch":
            if self._review_patch is None and not (self._pending_patch or self.proposal):
                self._error("There is no pending patch to review.")
            elif self._task is not None:
                self._error("Wait for the current run to finish before reviewing a patch.")
            else:
                self._reviewing_patch = True
                self._task = asyncio.create_task(self._drain(review_patch=True))
            return
        if kind != "steer":
            self._error("Unknown input message.")
            return

        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            self._error("Enter a message before sending it.")
            return

        if self._reviewing_patch:
            self._error("Approve or deny the patch review before steering.")
            return
        if self._task is None:
            self._error("Steering requires an active run.")
            return
        if "task_id" in message:
            key = message["task_id"]
            if (not self._in_turn or not isinstance(key, str) or not self._supervisor
                    or not self._supervisor.scheduler.steer(key, text)):
                self._error("Choose an active assignment from /agents.")
            else:
                self._emit({"type": "steering_applied", "text": text})
            return
        self._steering.append(text)
        self._emit(
            {"type": "queued", "kind": "steer", "count": len(self._steering), "text": text}
        )
        if self._approval is not None and not self._approval[1].done():
            self._approval[1].set_result("steered")

    def queue_prompt(self, message: dict[str, Any], claim: Callable[[str], bool] | None = None) -> str | None:
        """Return a refusal or accept once, without yielding between claim and enqueue."""
        if self._closed:
            return "This session is closed."
        if self._command and self._command != "compact":
            return "Finish the current command before sending a message."
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            return "Enter a message before sending it."
        if claim and not claim(text):
            return None
        self._record("input", {"message": message})
        self._prompts.append(text)
        self._trace(lambda t: t.queue_prompt())
        if self._task is None:
            self._task = asyncio.create_task(self._drain())
        else:
            self._emit(
                {"type": "queued", "kind": "prompt", "count": len(self._prompts), "text": text}
            )
        return None

    def _start_command(self, name: object, argument: object) -> None:
        if name in ("feedback", "checks", "diagnostics") and self.feedback:
            try:
                report = inspect_feedback(self.feedback, name)
            except (OSError, ValueError):
                self._send({"type": "error", "message": "Check .cipher/feedback.toml and workspace access."})
            else:
                self._send({"type": "message", "role": "assistant", "text": report})
            return
        if name == "context":
            self.show_context()
            return
        if not self._project or name not in ("skills", "trust", "verify", "memory", "exit", "clear", "microcompact", "compact") or not isinstance(argument, str):
            self._send({"type": "error", "message": "Unknown command."})
            return
        if self._task is not None:
            self._send({"type": "error", "message": "Wait for the current run to finish."})
            return
        self._command = name
        self._task = asyncio.create_task(self._run_command(name, argument))

    async def _run_command(self, name: str, argument: str) -> None:
        project = self._project
        assert project is not None
        try:
            if name == "compact":
                self._status("model")
                await self._compact()
                return
            if name == "microcompact":
                if not self._trim():
                    self._message("assistant", "No older tool output to trim.")
                return
            if name == "verify":
                if not self.feedback:
                    raise ValueError("Verification is unavailable in this session.")
                selected = await self.feedback.verify()
                report = feedback_summary(self.feedback) if selected else "No applicable verification checks."
                self._message("assistant", report)
                return
            if name == "trust":
                self._message("assistant", self.trust.review(project.memory.root, argument))
                return
            if name == "skills":
                result = project.skills.activate(argument, explicit=True) if argument else project.skills.inspect()
                self._private |= project.private
                self._message("assistant", result)
                return
            if name == "clear" or (name == "exit" and not project.memory.pending_count):
                self._status("model")
                if not await self._extract(clearing=True):
                    return
            if name == "memory" and argument != "review":
                self._message("assistant", project.memory.inspect())
            if project.memory.pending_count:
                ready = await project.memory.review(self._decide_memory)
                self._message("assistant", project.memory.last_review)
                self._update_pending()
                project.reload()
                self._private |= project.private
                if not ready:
                    return
            elif name == "memory" and argument == "review":
                self._message("assistant", "No pending memory suggestions.")
            if name == "clear":
                project.skills.clear()
                project.corrections.clear()
                if self.feedback:
                    self.feedback.begin_turn()
                    self.feedback.state.history.clear()
                project.reload()
                self._private = self._private_tools or project.private
                self._replace_history(self._history[:1], "clear")
                self._send({"type": "cleared"})
            if name == "exit":
                self._send({"type": "exit_ready"})
        except ValueError as error:
            self._error(str(error))
        except Exception:
            self._error("The command could not finish. Your conversation is still available.")
        finally:
            self._command = None
            if self._prompts and not self._closed:
                # The private command is absent from replay. Record the waiting
                # prompts as one ordinary batch, then resume without a false idle.
                for count, text in enumerate(self._prompts, 1):
                    self._record("input", {"message": {"type": "prompt", "text": text}})
                    if count > 1:
                        self._record("output", {"event": {
                            "type": "queued", "kind": "prompt", "count": count, "text": text,
                        }})
                await self._drain()
            else:
                self._task = None
                if not self._closed:
                    self.show_context()
                    self._send({"type": "status", "phase": "idle"})
                    self._notify_if_idle()

    def _notify_if_idle(self) -> None:
        if not self._notify_pending or not self._project:
            return
        self._notify_pending = False
        count = self._project.memory.pending_count
        if count:
            noun = "suggestion" if count == 1 else "suggestions"
            self._send({"type": "message", "role": "assistant",
                        "text": f"{count} memory {noun} pending · /memory to review"})

    async def _generate_context(self, purpose: str, prompt: str) -> str:
        # Automatic compaction belongs to the active prompt. Explicit local
        # commands and maintenance requests stay out of the replay tape.
        async def request(prepared: PreparedRequest) -> ModelResponse:
            if not self._in_turn or not self._telemetry:
                return await self._model.request(prepared.messages, prepared.tools)
            self._trace(lambda t: t.observe("model_request", {"messages": prepared.messages, "purpose": purpose}))
            try:
                response = await self._model.request(prepared.messages, prepared.tools)
            except (Exception, asyncio.CancelledError) as error:
                error_type = type(error).__name__
                self._trace(lambda t: t.observe("model_error", {"type": error_type}))
                raise
            self._trace(lambda t: t.observe("model_response", {
                "response": serialize_model_response(response), "purpose": purpose,
            }))
            return response

        return await generate(request, self._meter, prompt)

    async def _compact(self) -> bool:
        if not self._meter or len(self._history) < 3:
            self._send({"type": "warning", "message": "There is no earlier conversation to summarize."})
            return False
        self._send({"type": "message", "role": "assistant", "text": "Summarizing the conversation…"})
        await self._extract(clearing=False)
        self._notify_pending = True
        try:
            source = transcript(self._history, self._meter)
            text = await self._generate_context("summary", SUMMARY_PROMPT + source)
            summary = parse_summary(text)
            fresh = TokenMeter(self._meter.limits)
            current = fresh.snapshot(self._prepare())["used"]
            limit = fresh.limits.input_limit
            for history in summary_candidates(self._history, summary):
                used = fresh.snapshot(self._prepare(history))["used"]
                if used < current and (limit is None or used <= limit):
                    self._private = True
                    self._replace_history(history, "compact")
                    self._send({"type": "message", "role": "assistant", "text": "Conversation summarized."})
                    self.show_context()
                    return True
        except Exception:
            # A provider error or malformed summary may contain private context.
            pass
        self._send({"type": "warning", "message": "Could not make a shorter, valid summary. "
                    "Kept the original conversation."})
        return False

    def _trim(self) -> bool:
        self._fresh_results = False
        trimmed = trim_results(self._history)
        if all(a is b for a, b in zip(self._history, trimmed)):
            return False
        self._replace_history(trimmed, "microcompact")
        self._send({"type": "message", "role": "assistant", "text": "Trimmed older tool output."})
        return True

    def _replace_history(self, history: list[ModelMessage], reason: str) -> None:
        self._history = history
        self._history_change = reason
        self._fresh_results = False
        if self._meter:
            self._meter.reset()

    def _record_request(self, request: PreparedRequest) -> None:
        # Workspace sections are reapplied at runtime and excluded from the tape.
        def payload() -> dict[str, Any]:
            data = serialize_model_request(self._history, request.tools)
            if self._history_change:
                data["history_change"] = self._history_change
            return data

        self._record("model_request", payload, prepared=request)
        self._history_change = None

    async def _extract(self, *, clearing: bool) -> bool:
        if self._specialist or not self._project or not self._meter or len(self._history) < 2:
            return True
        source = transcript(self._history, self._meter, memory=True)
        if not source:
            return True
        while True:
            try:
                await self._project.memory.extract(source, lambda prompt: self._generate_context("memory", prompt))
                self._update_pending()
                return True
            except ValueError:
                if not clearing:
                    self._send({"type": "warning", "message": "No new memories could be extracted. "
                                "Existing suggestions are still available."})
                    return True
                decision = await self._decide_memory(
                    "retry_extraction", "Could not extract new project memories. Retry, skip extraction "
                    "and review existing suggestions, or cancel to keep the conversation.",
                )
                if decision != "approved":
                    return decision == "denied"
                self._status("model")

    async def _decide_memory(self, name: str, details: str) -> ApprovalDecision:
        return await self._request_approval(name, details, tool_call_id=uuid4().hex)

    async def _review_changes(self, preview: str) -> bool:
        if self._closed or self._steering:
            return False
        self._reviewing_changes = True
        try:
            decision = await self._request_approval("apply_changes", preview, tool_call_id=uuid4().hex)
            self._status("tool")
            return decision == "approved" and not self._closed and not self._steering
        finally:
            self._reviewing_changes = False

    def _update_pending(self) -> None:
        if self._project:
            self._pending_count = self._project.memory.pending_count
            self._send({"type": "memory_pending", "count": self._pending_count})

    async def close(self) -> None:
        self._record("session_close", {})
        self._closed = True
        if self._pending_patch:
            self._pending_patch.close()
            self._pending_patch = None
        self._set_approval_state(False)
        while self._prompts:
            self._prompts.popleft()
            self._trace(lambda t: t.cancel_queued())
        self._steering.clear()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if clear_logs := getattr(self._tools, "clear_logs", None):
            clear_logs()
        if runtime := getattr(self._tools, "runtime", None):
            await runtime.close()
        if self._services:
            await self._services.close()
        if self.feedback:
            await self.feedback.close()
        if self.verification:
            await self.verification.close()

    def configure_verification(self, remote=None) -> None:
        if not self.feedback or self.verification:
            raise RuntimeError("Verification needs a feedback engine and can only be configured once.")
        self.verification = VerificationSession(
            self.feedback, self.approve_verification, remote,
            dependencies=self._local.dependencies if self._local else None,
        )

    async def approve_verification(
        self, command: Callable[[], VerificationCommand | Awaitable[VerificationCommand]],
    ) -> bool:
        async def resolve() -> VerificationCommand:
            value = command()
            return await value if inspect.isawaitable(value) else value

        if self._closed or self._steering or self._approval:
            return False
        request = await resolve()
        protected = destructive_git("verification", {"argv": request.argv})
        local = (not protected and self._in_turn and self.verification is not None
                 and self.verification.isolated)
        if self._owner.unattended:
            return local or (not protected and self._in_turn and self._sandbox_activity is not None
                             and getattr(self._tools, "automatic_ready", False) is True)
        if local and self._owner._approve_all:
            self.verification.guard_launch = self._grant_guard()
            return True
        if (not protected and self._in_turn and self._sandbox_activity is not None
                and getattr(self._tools, "automatic_ready", False) is True):
            return True
        if not protected and self.trust.trusted(request):
            return True
        self._trust_requested = False
        self._verification_prompt = True
        try:
            decision = await self._request_approval(
                "destructive_git" if protected else "verification", request.preview,
                tool_call_id=uuid4().hex, allow_all=local,
            )
            if decision != "approved" or self._closed or self._steering:
                return False
            if local and self._owner._approve_all:
                self.verification.guard_launch = self._grant_guard()
            if request != await resolve():
                self._send({"type": "warning", "message": "The check changed during approval. It did not run."})
                return False
            if self._trust_requested and not protected:
                self.trust.grant(request)
            return True
        finally:
            self._verification_prompt = False
            self._trust_requested = False

    def _set_approval_state(self, active: bool) -> None:
        if self._approve_all != active:
            self._approval_revision += 1
            self._approve_all = active
            self._send({"type": "approval_state", "active": active})

    def _grant_guard(self) -> Callable[[], None]:
        if self._specialist:
            return self._owner._grant_guard()
        revision = self._approval_revision

        def check():
            if (not self._in_turn or self._closed or self._steering or not self._approve_all
                    or self._approval_revision != revision):
                raise PermissionError("The session approval is no longer active.")

        return check

    def _accept_approval(self, message: dict[str, Any]) -> None:
        approved = message.get("approved")
        if not isinstance(approved, bool):
            self._error("Approval must be allowed or denied.")
            return
        if self._approval is None:
            self._error("This approval is no longer pending.")
            return
        approval_id, decision = self._approval
        if message.get("approval_id") != approval_id or decision.done():
            self._error("This approval is no longer pending.")
            return
        if "all" in message:
            if (message["all"] is not True or not approved or not self._allow_all
                    or message.get("trust") or message.get("cancelled")):
                self._error("Approve all is unavailable for this decision.")
                return
            self._set_approval_state(True)
        if self._requester._verification_prompt and approved:
            self._requester._trust_requested = message.get("trust") is True
        if self._command and message.get("cancelled") is True:
            decision.set_result("cancelled")
        else:
            decision.set_result("approved" if approved else "denied")

    async def _drain(self, *, review_patch: bool = False) -> None:
        try:
            if review_patch:
                try:
                    await self._run_patch_review()
                finally:
                    self._reviewing_patch = False
            while self._prompts:
                prompt = self._prompts.popleft()
                history = list(self._history)
                previous_turn = self._turn_id
                self._active_prompt = asyncio.create_task(self._run_turn(prompt))
                try:
                    await self._active_prompt
                except asyncio.CancelledError:
                    # A task cancelled before its first step never entered _run_turn.
                    if self._turn_id == previous_turn:
                        self._trace(lambda t: t.cancel_queued())
                    if self._closed or asyncio.current_task().cancelling():
                        raise
                    # Never send a half-finished tool exchange on the next turn.
                    self._replace_history(history, "cancel")
                    self._message("assistant", "Prompt cancelled.")
                finally:
                    self._active_prompt = None
        finally:
            self._task = None
            if not self._closed:
                self._status("idle")
                self._notify_if_idle()

    def restore_proposal(self, session_id, *, before_proposal=None):
        self.saved_id = session_id
        self._before_proposal = before_proposal
        self.proposal = recovery.load(session_id, self._tools.root)

    def remember_patch(self, files, reason, *, local=None, blocked=False):
        if self.saved_id:
            if self._before_proposal:
                self._before_proposal(self)
                self._before_proposal = None
            self.proposal = recovery.remember(self.saved_id, self._tools.root, files, reason,
                                              guest_root=None if local else self._tools.root_identity,
                                              local=local, blocked=blocked)

    async def publish_patch(self, apply):
        if not self.saved_id:
            await apply()
            return
        revision = self._approval_revision
        async with session_store.publication_lock(self._tools.root):
            if self._closed or self._steering or revision != self._approval_revision:
                raise ActionBlocked("Publication interrupted. Changes saved for review.")
            if self._review_patch and getattr(self._tools, "vm_id", None):
                self._require_unattended_guest()
            recovery.mark_applying(self.saved_id)
            await apply()
            patch = self.proposal
            self.result.applied_files = tuple(change.path for change in patch.files._changes)
            if self.local_snapshot is not None:
                self.local_snapshot.advance(self._tools.root, patch.files, patch.created, patch.removed)
            self.forget_patch()

    def forget_patch(self):
        if self.proposal:
            recovery.forget(self.saved_id)
            self.proposal = None

    def _publication(self, state, changes=(), *, verified=False):
        if self.on_publication:
            self.on_publication(self._turn_id, state, changes, verified)

    async def _run_patch_review(self) -> None:
        self._status("tool")
        try:
            patch = self.proposal or self._pending_patch or await self._review_patch()
            if patch is None:
                self._publication("unchanged")
                self._message("assistant", "There are no sandbox changes to apply.")
                return
            if self.saved_id and patch is not self.proposal and self._review_patch:
                # Guest services can produce additional changes after a turn ends.
                self.remember_patch(patch.patch, "Guest changes awaiting review.",
                                    blocked=not self._tools.automatic_ready)
                patch = self.proposal
            decision = await self._request_approval("apply_patch", patch.preview, tool_call_id=uuid4().hex)
            if decision != "approved":
                self._publication("denied")
                return
            self._status("tool")
            if patch is self.proposal:
                live = None
                if self._review_patch and getattr(self._tools, "vm_id", None):
                    live = await self._review_patch()
                    self._require_unattended_guest()
                    if not live or live.patch != patch.files:
                        raise ValueError("The guest changed during review. Reopen this conversation.")
                await self.publish_patch(patch.apply)
                if live:
                    self._tools.baseline = live.snapshot
                self._publication("applied", patch.files._changes)
                self._message("assistant", "Applied the reviewed patch. Verification remains incomplete.")
                return
            await patch.apply()
            if self.on_publication:
                if self._pending_patch:
                    self._publication("applied", patch.changes._files._changes)
                else:
                    checked = self._verified_guest is not None and self._verified_guest == patch.snapshot
                    self._publication("applied", patch.patch._changes, verified=checked)
        except (ValueError, RuntimeError, OSError) as error:
            self._publication("failed")
            self._error(f"Patch could not be applied: {error}")
            return
        if self._pending_patch:
            self._pending_patch.close()
            self._pending_patch = None
            self._message("assistant", "Applied the reviewed Local patch. Verification remains incomplete.")
        else:
            self._message("assistant", "Sandbox patch applied locally.")

    async def _run_turn(self, prompt: str) -> None:
        self.result = TurnResult()
        self._blocker = None
        self._turn_id += 1
        self._denials.clear()
        if self._supervisor:
            self._supervisor.begin(prompt)
        if self.feedback:
            self.feedback.begin_turn()
        if self._project:
            self._project.invoke(prompt)
            self._private |= self._project.private
        self._trace(lambda telemetry: telemetry.start_turn(prompt))
        outcome: TurnOutcome = "failed"
        error_type = None
        self._in_turn = True
        try:
            self._message("user", prompt)
            try:
                if self.proposal:
                    self._message("assistant", "This chat has unapplied changes. Use /apply to review or Ctrl+N for a new chat.")
                    error_type = "TaskBlocked"
                else:
                    outcome, error_type = await self._run(prompt)
            except asyncio.CancelledError:
                outcome = "interrupted"
                raise
            except BudgetExceeded as error:
                error_type = "BudgetExceeded"
                self._message("assistant", f"Stopped before completion. {error} Verification incomplete.")
            except Exception as error:
                # Provider exception bodies can contain credentials or request data.
                error_type = type(error).__name__
                self._report_argument_errors()
                if error_type == "InputLimitExceeded":
                    self._error("Model input limit reached. Kept the conversation. Try /compact or /clear.")
                else:
                    self._error(f"The run failed ({error_type}).")
            finally:
                if self._steering:
                    self._steering.clear()
                    self._error("Queued steering could not be applied because the run ended.")
        finally:
            self._in_turn = False
            try:
                await self._finish_task(outcome)
            except Exception:
                if not self.unattended:
                    raise
                outcome, error_type = "failed", "CleanupFailed"
                self.result.message = f"{self.result.message}\nCould not confirm sandbox cleanup.".strip()
            finally:
                if outcome != "completed":
                    self._publication("cancelled" if outcome == "interrupted" else
                                      "review" if self._pending_patch or self.proposal else "failed")
                elif not self.result.files_modified:
                    self._publication("review" if self._verified_guest is not None or self.proposal else "unchanged")
                self.result.outcome = outcome
                self.result.error_type = error_type
                self._trace(lambda telemetry: telemetry.finish_turn(outcome, error_type))

    async def _finish_task(self, outcome: TurnOutcome) -> None:
        try:
            try:
                if self._supervisor:
                    await self._supervisor.finish()
            finally:
                await self._end_task()
            if self.saved_id:
                if self._workspace and self._workspace.work._before and not self.proposal:
                    await self._workspace.publish(self, "The task ended before publication.")
                elif self._review_patch and getattr(self._tools, "vm_id", None) and not self.proposal:
                    patch = await self._review_patch()
                    if patch:
                        self.remember_patch(patch.patch, "Unapplied guest changes.",
                                            blocked=not self._tools.automatic_ready)
        finally:
            if self._workspace:
                await self._workspace.exit(self)
                self._workspace = None
        if self._project and not self._closed:
            if self.feedback and outcome == "completed":
                self._project.memory.propose_lessons(self.feedback.state.history)
            if self._project.memory.pending_count != self._pending_count:
                self._update_pending()
                self._notify_pending = True

    async def _end_task(self):
        keep, self._keep_servers = self._keep_servers, set()
        self._running_servers.clear()
        try:
            if self.verification:
                if self.feedback:
                    await self.feedback.cancel()
                await self.verification.end_task()
        finally:
            if self._local:
                await asyncio.gather(self._local.end_task(), self._services.end_task())
            elif self._sandbox_activity and (finish := getattr(self._tools, "end_task", None)):
                try:
                    await finish(keep)
                except Exception:
                    if self.unattended:
                        raise
                    self._error("Could not confirm MicroVM cleanup. Restart the sandbox before continuing.")

    def _service_result(self, arguments, result):
        name = arguments.get("name")
        if not isinstance(name, str):
            return
        with suppress(ValueError, TypeError):
            state = json.loads(result)
            if isinstance(state, dict):
                if state.get("status") in {"ready", "running"} and arguments.get("action") == "start":
                    self._running_servers.add(name)
                    self._send({"type": "warning", "message": f"{name} is running. Enter /keep {name} to keep it after this task."})
                elif state.get("status") in {"stopped", "crashed", "exited", "timeout"}:
                    self._running_servers.discard(name)
                    self._keep_servers.discard(name)

    async def _request_model(self) -> tuple[PreparedRequest, ModelResponse]:
        request = self._prepare()
        reduced = None
        for attempt in range(2):
            snapshot = self._meter.snapshot(request) if self._meter else None
            if snapshot:
                self._send(snapshot)
            self._record_request(request)
            try:
                if snapshot and snapshot["input_limit"] is not None and snapshot["used"] > snapshot["input_limit"]:
                    self._send({"type": "warning", "message": "Input exceeds the model limit. "
                                "Use /microcompact, /compact or /clear to free space."})
                    raise InputLimitExceeded
                response = await self._model.request(request.messages, request.tools)
            except (Exception, asyncio.CancelledError) as error:
                if not overflow(error):
                    self._record("model_error", {"type": type(error).__name__})
                    if attempt:
                        self.show_context()
                    raise
                retry = False
                if attempt == 0:
                    if isinstance(error, RecordedOverflow):
                        retry = error.retry
                    else:
                        reduced = shorten(self._history)
                        # Descriptions can be fetched again. Preserve active skill instructions.
                        sections = tuple((key, text) for key, text in request.sections
                                         if not (key == "skills" and text.startswith("Select relevant skills")))
                        smaller = prepare_request(reduced, request.tools, sections=sections)
                        if self.feedback:
                            smaller = with_feedback(smaller, feedback_summary(self.feedback))
                        fresh = TokenMeter(self._meter.limits if self._meter else ModelLimits())
                        retry = fresh.snapshot(smaller)["used"] < fresh.snapshot(request)["used"]
                        request = smaller
                self._record("model_error", {"type": "ContextOverflow", "retry": retry})
                if not retry:
                    self.show_context()
                    raise InputLimitExceeded from None
                self._send({"type": "warning", "message": "The model rejected the input size. "
                            "Retrying once with shorter context."})
                continue
            if reduced is not None and reduced != self._history:
                self._replace_history(reduced, "recovery")
            private_names = set(getattr(self._tools, "private_tool_names", ()))
            private_names.update({"delegate", "review_integration", "fetch_source"})
            if self.verification:
                private_names.add(LANGUAGE_TOOL.name)
            if self._project:
                private_names.update(tool.name for tool in PROJECT_TOOLS)
            if any(
                isinstance(part, ToolCallPart) and part.tool_name in private_names
                for part in response.parts
            ):
                self._private = True
            self._record("model_response", lambda: {"response": serialize_model_response(response)})
            return request, response
        raise InputLimitExceeded

    async def _before_request(self) -> None:
        if not self._meter:
            return
        usage = self._meter.snapshot(self._prepare())
        action = threshold(usage["used"], usage["input_limit"])
        if action == "compact":
            await self._compact()
        elif action == "microcompact" and self._fresh_results:
            self._trim()

    async def _verify_completion(self) -> Verdict | None:
        engine = self.feedback
        if not engine:
            return None
        try:
            await engine.refresh_changes()
            if not engine.state.changed_files:
                return None
            settings = feedback_settings(engine.root)
            if not settings.active("verification"):
                return Verdict("unverified", "Verification is disabled in .cipher/feedback.toml.")
            await engine.finish_batch()
            engine.max_repair_attempts = settings.max_repair_attempts
            checks = await engine.dispatch("completion_requested")
            if checks and await engine.refresh_changes():
                return Verdict("unverified", "The workspace changed during verification.", unsafe_workspace=True)
        except BudgetExceeded:
            raise
        except (ValueError, OSError):
            return Verdict("unverified", "Check the workspace and its verification settings.", unsafe_workspace=True)
        except (RuntimeError, KeyError, TypeError):
            return Verdict("unverified", "Could not confirm the current workspace contents.", unsafe_workspace=True)
        verdict = assess(engine, checks)
        if self.saved_id and verdict.action == "pass" and not verdict.detail:
            # Documentation-only edits have no required checks either.
            return Verdict("unverified", "No applicable verification was available.", no_applicable_check=True)
        if verdict.action == "blocked":
            if engine.repair_attempts >= engine.max_repair_attempts:
                return Verdict("blocked", f"Stopped after {engine.repair_attempts} repair attempts. {verdict.detail}")
            if engine.last_request != engine.state.revision:
                engine.last_request = engine.state.revision
                engine.notices.append(
                    f"Repair {engine.repair_attempts + 1} of {engine.max_repair_attempts}. "
                    "Investigate the failed verification, correct the issue and recheck it."
                )
                return Verdict("retry", verdict.detail)
        # Documentation can pass the edit policy without a check summary.
        # Keep that decision for publication and recheck the combined tree independently.
        return verdict

    def _repair_stop(self) -> bool:
        return bool(self.feedback and self.feedback.exhausted)

    def _require_unattended_guest(self) -> None:
        if not getattr(self._tools, "automatic_ready", False):
            raise ActionBlocked(getattr(self._tools, "isolation_error", ISOLATION_REQUIRED))

    async def _publish_result(self, verdict: Verdict | None, answer: str = ""):
        """Settle the checked bytes before closing either kind of workspace."""
        failed = verdict is not None and verdict.action != "pass" and not verdict.no_applicable_check
        if self.unattended:
            if verdict and (verdict.action != "pass" or verdict.detail):
                self.result.verification = {"pass": "passed", "blocked": "failed",
                                            "unverified": "unverified"}[verdict.action]
        else:
            self.result.verification = verdict.action if verdict else "not_required"
        held = ""
        try:
            if self._supervisor and self._supervisor.conflicts:
                raise ActionBlocked("Unresolved specialist conflict.")
            if verdict and verdict.unsafe_workspace:
                raise ActionBlocked(verdict.detail)
            if self._workspace:
                held = await self._workspace.publish(self, verdict=verdict)
            elif self._review_patch and getattr(self._tools, "vm_id", None):
                patch = await self._review_patch()
                if patch:
                    reason = review_reason(patch.patch, verdict, unattended=self.unattended)
                    self.remember_patch(patch.patch, reason or "Guest changes awaiting review.",
                                        blocked=not self._tools.automatic_ready)
                    self._require_unattended_guest()
                    if not self.verification or patch.snapshot != self.verification.observed_files:
                        raise ActionBlocked("The MicroVM workspace changed after verification.")
                    if reason:
                        held = "Use /apply to review saved guest changes."
                    else:
                        await self.publish_patch(patch.apply)
                        self.result.files_modified = patch.file_count
                        self._publication("applied", patch.patch._changes, verified=verdict.action == "pass")
        except BudgetExceeded:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            message = f"Could not apply changes. {error}"
            self._message("assistant", message)
            if isinstance(self._history[-1], ModelResponse):
                self._history[-1] = ModelResponse(parts=[TextPart(message)])
            return "failed", "PublicationFailed"
        if self._steering:
            return None
        if failed or held:
            detail = verdict.detail if verdict else "No verification decision."
            answer = f"Unverified · {detail} {held}".strip()
        elif verdict and verdict.no_applicable_check:
            answer += f"\n\nWarning · Unverified. {verdict.detail}"
        elif not self.unattended and verdict and verdict.detail:
            answer += f"\n\nVerification · {verdict.detail}"
        if (failed or held or (verdict and verdict.no_applicable_check)) and isinstance(self._history[-1], ModelResponse):
            self._history[-1] = ModelResponse(parts=[TextPart(answer)])
        self._message("assistant", answer)
        if held and not failed and not (verdict and verdict.no_applicable_check):
            return "failed", "PublicationFailed"
        return ("failed", "VerificationIncomplete") if failed or held else ("completed", None)

    async def _run(self, prompt: str) -> tuple[Literal["completed", "failed"], str | None]:
        self._argument_errors.clear()
        self._history.append(ModelRequest(parts=[UserPromptPart(prompt)]))

        for index in range(self._max_model_calls):
            if self.feedback:
                self.feedback.on_budget(self._max_model_calls - index)
            self._status("model")
            await self._before_request()
            if self._steering:
                self._apply_steering()
            with self._stage("model"):
                request, response = await self._request_model()
            self._history.append(response)
            if self._meter:
                self._meter.observe(request, response)
                self.show_context()
            calls = [part for part in response.parts if isinstance(part, ToolCallPart)]

            text = "\n".join(part.content for part in response.parts if isinstance(part, TextPart))
            if not self._steering and not calls:
                if text.strip():
                    verdict = await self._verify_completion()
                    if (not self._specialist and self._supervisor and self._supervisor.conflicts
                            and (not verdict or verdict.action == "pass")):
                        verdict = Verdict("unverified", "A specialist conflict still needs supervisor review.")
                    if self._steering:
                        self._apply_steering()
                        continue
                    if self._supervisor and not self._specialist:
                        self._trace(lambda t: t.observe("verdict", {
                            "status": verdict.action if verdict else "pass", "repairs": self.feedback.repair_attempts,
                        }))
                    if verdict:
                        self._private = True
                        self._record("verification", {"action": verdict.action})
                        if verdict.action == "retry":
                            if self.unattended:
                                self._send({"type": "repair", "attempt": self.feedback.repair_attempts + 1})
                            # Keep the last genuine tool results as the next request.
                            self._history.pop()
                            if self._meter:
                                self._meter.reset()
                            continue
                    if self.unattended or self.saved_id:
                        result = await self._publish_result(verdict, text)
                        if result is None:
                            self._apply_steering()
                            continue
                        return result
                    self.result.verification = verdict.action if verdict else "not_required"
                    if self._review_patch and self.verification:
                        self._verified_guest = (self.verification.observed_files
                                                if verdict and verdict.action == "pass" else None)
                    if verdict:
                        if verdict.action != "pass":
                            text = f"Unverified · {verdict.detail}"
                            if self._workspace:
                                text += await self._workspace.publish(self, verdict.detail)
                            if self._steering:
                                self._apply_steering()
                                continue
                            self._history[-1] = ModelResponse(parts=[TextPart(text)])
                            self._message("assistant", text)
                            return "failed", "VerificationIncomplete"
                    if self._workspace:
                        try:
                            await self._workspace.publish(self)
                            if self._steering:
                                self._apply_steering()
                                continue
                        except (ValueError, RuntimeError, OSError) as error:
                            message = f"Could not publish the checked changes. {error}"
                            self._history[-1] = ModelResponse(parts=[TextPart(message)])
                            self._message("assistant", message)
                            return "failed", "PublicationFailed"
                    if verdict and verdict.detail:
                        text = f"{text}\n\nVerification · {verdict.detail}"
                    self._message("assistant", text)
                    return "completed", None
                self._report_argument_errors()
                self._error("The model returned no text or tool calls.")
                return "failed", "EmptyModelResponse"

            if index + 1 == self._max_model_calls:
                self._record_tool_results(
                    [
                        await self._run_tool(
                            call, skip_reason="Skipped because the run reached its model call limit.",
                        )
                        for call in calls
                    ]
                )
                break

            revision = self.feedback.state.revision if self.feedback else None
            results = []
            for call in calls:
                reason = str(self._blocker) if self._blocker else None
                results.append(await self._run_tool(call, skip_reason=reason))
            self._record_tool_results(results)
            if isinstance(self._blocker, BudgetExceeded):
                raise self._blocker
            if self._blocker:
                self._message("assistant", str(self._blocker))
                return "failed", "TaskBlocked"
            if self.feedback:
                await self.feedback.finish_batch()
                if self.feedback.repairs:
                    self.feedback.repairs.end_batch(changed=self.feedback.state.revision != revision)
                    self.feedback.repair_attempts = self.feedback.repairs.attempts
            if self._steering:
                self._apply_steering()
            elif self._repair_stop():
                self._private = True
                self._record("verification_stop", {})
                attempts = self.feedback.repair_attempts if self.feedback else 0
                detail = feedback_summary(self.feedback) if self.feedback else ""
                if self.unattended:
                    return await self._publish_result(
                        Verdict("blocked", f"Stopped after {attempts} repair attempts. {detail}")
                    )
                if self._workspace:
                    detail += await self._workspace.publish(self, "Repair attempts exhausted.")
                self._message("assistant", f"Unverified after {attempts} repair attempts.\n{detail}")
                return "failed", "VerificationIncomplete"

        self._report_argument_errors()
        self._error(f"The run reached its limit of {self._max_model_calls} model calls.")
        return "failed", "ModelCallLimitReached"

    def _apply_steering(self) -> None:
        prompts: list[ModelRequestPart] = []
        while self._steering:
            text = self._steering.popleft()
            if self._project:
                self._project.invoke(text)
                self._private |= self._project.private
            prompts.append(UserPromptPart(text))
            self._emit({"type": "steering_applied", "text": text})
        self._history.append(ModelRequest(parts=prompts))

    async def _run_tool(
        self, call: ToolCallPart, *, skip_reason: str | None = None
    ) -> ToolReturnPart:
        self._record(
            "tool_action", {"name": call.tool_name, "arguments": call.args}, tool_call_id=call.tool_call_id,
        )
        try:
            result = (
                self._result(call, skip_reason, "interrupted")
                if skip_reason is not None else await self._perform_tool(call)
            )
        except asyncio.CancelledError:
            self._record("tool_outcome", {
                "name": call.tool_name, "outcome": "interrupted", "content": "The session closed.",
            }, tool_call_id=call.tool_call_id)
            raise
        if result.outcome == "denied":
            self._denials.append(f"{call.tool_name} denied.")
        if self.feedback:
            self.feedback.on_tool(call.tool_name, result.outcome, str(result.content))
        self._record("tool_outcome", {
            "name": call.tool_name, "outcome": result.outcome, "content": result.content,
        }, tool_call_id=call.tool_call_id)
        return result

    @staticmethod
    def _check_metrics(engine: FeedbackEngine, run: Run, result: CheckResult) -> dict[str, Any]:
        # Check identifiers include paths. Export only the category and counts.
        name = run.check.name.removeprefix("baseline:").partition(":")[0]
        metrics = {
            # A retry can use an equal Run at the same revision. Match callbacks by identity.
            "run_key": id(run),
            "name": name if name in {"lint", "tests", "build", "review", "lsp"} else "other",
            "baseline": run.check.name.startswith("baseline:"), "status": result.status,
            "revision": run.revision, "duration_ms": result.duration_ms, "repairs": engine.repair_attempts,
        }
        if result.status != "running" and run.check in engine.state.results:
            diff = engine.comparison(run.check)
            metrics.update(new=len(diff.new), existing=len(diff.existing),
                           resolved=len(diff.resolved), unknown=len(diff.unknown))
        return metrics

    def _trace[T](self, apply: Callable[[AgentTelemetry], T]) -> T | None:
        if self._telemetry is None:
            return
        try:
            return apply(self._telemetry)
        except Exception:
            self._telemetry = None
            with suppress(Exception):
                self._send({"type": "warning", "message": "Logfire tracing failed. You can keep using Cipher."})

    def _record(
        self, kind: str, data: dict[str, Any] | Callable[[], dict[str, Any]], *, tool_call_id: str | None = None,
        prepared: PreparedRequest | None = None,
    ) -> None:
        # Project commands are local controls. Their previews, decisions and auxiliary
        # requests never become prompts or tape inputs that replay could act on.
        if self._command and kind != "session_close":
            return
        if self._observe is None and self._telemetry is None:
            return
        payload = data() if callable(data) else data
        # Protect the original model call before an edit preview or a checker
        # can echo a credential. Replay keeps the shape of private interactions.
        if not self._private and kind in {
            "input", "model_response", "tool_prepared", "tool_executed", "tool_prepare_error", "tool_execute_error",
        }:
            self._private = contains_credentials(payload)
        # Verification previews and grants are local controls. Replay consumes
        # the resulting evidence without opening a prompt or consulting grants.
        if (self._requester._verification_prompt or self._reviewing_changes) and (
            kind == "approval_decision"
            or (kind == "input" and payload["message"].get("type") == "approval")
            or (kind == "output" and payload["event"]["type"] not in ("queued", "steering_applied"))
        ):
            return
        if self._observe is not None:
            recorded = private_event(kind, payload) if self._private and kind != "session_close" else payload
            self._observe(kind, recorded)
        # Replay deliberately omits project instructions. Logfire needs the actual
        # prepared messages, and screens the full conversation before export.
        target = self
        if kind == "approval_decision" or (
            kind in ("input", "output")
            and payload.get("event", payload.get("message", {})).get("type") in (
                "approval", "approval_required", "approval_resolved",
            )
        ):
            target = self._requester
        target._trace(lambda t: t.observe(
            kind, {**payload, "messages": prepared.messages} if prepared else payload, tool_call_id=tool_call_id,
        ))

    def _emit(self, event: dict[str, Any]) -> None:
        self._record("output", {"event": event})
        self._send(event)

    async def _before_tool(
        self, name: str, arguments: dict[str, Any],
    ) -> tuple[FeedbackEngine | None, Snapshot | None]:
        if name == "delegate" and self._supervisor and not self._supervisor.may_write(arguments):
            return None, None
        if self.feedback and name in {"write", "edit", "delete", "bash", "service", "terminal", "browser",
                                       "verify_http", "delegate", "review_integration"}:
            if name in {"write", "edit", "delete"}:
                path = Path(arguments["path"])
                if path.is_absolute() and not path.is_relative_to(self.feedback.root):
                    return None, None
            return self.feedback, await self.feedback.before_tool(name, arguments)
        return None, None

    async def _perform_tool(self, call: ToolCallPart) -> ToolReturnPart:
        if self._steering:
            return self._result(call, _STEERED, "interrupted")

        name = call.tool_name
        call_id = call.tool_call_id
        self._status("tool")
        guard = None

        def check_grant():
            if guard:
                guard()

        try:
            arguments = self._arguments(call)
            self._record("tool_prepare", {"name": name, "arguments": arguments}, tool_call_id=call_id)
            try:
                if self.unattended and name == _BLOCKED.name:
                    reason = arguments.get("reason")
                    if not isinstance(reason, str) or not reason.strip():
                        raise ToolArgumentError("Give a reason for stopping.")
                    raise ActionBlocked(reason.strip())
                special = self._supervisor.prepare(self, name, arguments) if self._supervisor else None
                if self._local and self.verification and not self._specialist:
                    staged = name in {"write", "edit", "bash"} or (
                        name == "delegate" and self._supervisor and self._supervisor.may_write(arguments))
                    if self.saved_id and name in {"read", "grep", "glob", "delegate", "service", "terminal",
                                                  "review_integration", LANGUAGE_TOOL.name}:
                        staged = True
                    if staged and not self._workspace:
                        work = PromptWorkspace(self)
                        try:
                            await work.enter(self)
                        except BaseException:
                            await work.exit(self)
                            raise
                        self._workspace = work
                    if self._workspace and isinstance(arguments.get("path"), str):
                        path = Path(arguments["path"])
                        if path.is_relative_to(self._workspace.work.root):
                            arguments = {**arguments, "path": str(path.relative_to(self._workspace.work.root))}
                if special:
                    prepared = special
                elif self.verification and name == LANGUAGE_TOOL.name:
                    prepared = LocalTool(None, lambda: self.verification.query(arguments))
                elif self._project and name in {tool.name for tool in PROJECT_TOOLS}:
                    prepared = self._project.prepare(name, arguments)
                elif self._services and name in {"terminal", "service"}:
                    prepared = await self._services.prepare(name, arguments)
                elif self._local and name in {"read", "grep", "glob", "write", "edit", "bash", "command_output"}:
                    prepared = await self._local.prepare(name, arguments, guard=check_grant,
                                                         unattended=self._owner.unattended)
                elif self._sandbox_activity is None:
                    prepared = await self._tools.prepare(name, arguments)
                else:
                    details = [f"Turn {self._turn_id} · {name} · {call_id}"]
                    for key in ("path", "cwd", "command"):
                        if isinstance(arguments.get(key), str):
                            details.append(arguments[key])
                    self._sandbox_activity("Tool requested", "\n".join(details))
                    prepared = await self._tools.prepare_call(name, arguments, call_id)
                approval = prepared.approval
                self._argument_errors.pop(name, None)
            except (Exception, asyncio.CancelledError) as error:
                self._record("tool_prepare_error", {
                    "type": type(error).__name__, "message": str(error),
                }, tool_call_id=call_id)
                raise
            eligible = (self._in_turn and getattr(prepared, "auto_eligible", False) is True
                        and not destructive_git(name, arguments))
            remote = self._sandbox_activity is not None
            automatic = eligible and (getattr(self._tools, "automatic_ready", False) if remote else self._owner._approve_all)
            if self._owner.unattended and approval is not None:
                if destructive_git(name, arguments):
                    raise ActionBlocked("Destructive Git operations are blocked.")
                if remote:
                    self._require_unattended_guest()
                if name not in {"write", "edit", "delete", "bash", "terminal", "service", "browser", "verify_http"}:
                    raise ActionBlocked(f"{name} requires interactive review.")
                automatic = True
            self._record("tool_prepared", {
                "approval": approval, **({"auto_eligible": True} if eligible else {}),
                **({"automatic": True} if automatic else {}),
            }, tool_call_id=call_id)
            if self._steering:
                return self._result(call, _STEERED, "interrupted")
            if approval is not None and not automatic:
                decision = await self._request_approval(
                    name, approval, tool_call_id=call_id, allow_all=eligible and not remote,
                )
                if decision == "steered":
                    return self._result(call, _STEERED, "interrupted")
                if decision == "expired":
                    return self._finish_tool(call, "Approval expired. The command did not run.", "interrupted")
                if decision == "denied":
                    return self._finish_tool(call, "The user denied this action.", "denied")
                self._status("tool")

            # Preserve an accepted tool approval, but honor new steering while
            # the baseline or its separate approval is still pending.
            if eligible and not remote and self._owner._approve_all:
                guard = self._grant_guard()
                if self._owner._workspace and name in {"write", "edit", "bash"}:
                    self._owner._workspace.grants.add(self._owner._approval_revision)
            queued = len(self._steering)
            monitor, before = await self._before_tool(name, arguments)
            if len(self._steering) > queued:
                return self._result(call, _STEERED, "interrupted")
            check_grant()
            if monitor and monitor.repairs and name in {"write", "edit", "delete", "bash"}:
                monitor.repairs.reserve(monitor.max_repair_attempts)
            with self._stage("tool", name):
                self._emit({"type": "tool", "name": name, "phase": "started", "text": ""})
                self._record("tool_execute", {"name": name}, tool_call_id=call_id)
                try:
                    result = None
                    try:
                        result = await prepared.execute()
                        if name == "service":
                            self._service_result(arguments, result)
                    finally:
                        if monitor and not self._closed:
                            await monitor.after_tool(name, arguments, before, result)
                except (Exception, asyncio.CancelledError) as error:
                    self._record("tool_execute_error", {
                        "type": type(error).__name__, "message": str(error),
                    }, tool_call_id=call_id)
                    raise
                payload = {"result": str(result)}
                if isinstance(result, CommandResult):
                    self._private = True
                    payload["command"] = {
                        "exit_code": result.exit_code, "duration_ms": result.duration_ms,
                        "truncated": result.truncated, "timed_out": result.timed_out,
                    }
                self._record("tool_executed", payload, tool_call_id=call_id)
        except (ActionBlocked, BudgetExceeded) as error:
            self._blocker = error
            return self._finish_tool(call, str(error), "denied" if isinstance(error, ActionBlocked) else "interrupted")
        except ToolArgumentError as error:
            # Give the model immediate feedback and show only unresolved errors in chat.
            self._argument_errors[name] = f"Tool error: {error}"
            self._emit({"type": "tool", "name": name, "phase": "finished", "text": ""})
            return self._result(call, self._argument_errors[name], "failed")
        except Exception as error:
            if self._owner.unattended and isinstance(error, IsolationUnavailable):
                self._blocker = ActionBlocked(str(error))
                return self._finish_tool(call, str(error), "denied")
            return self._finish_tool(call, f"Tool error: {error}", "failed")
        if isinstance(result, CommandResult):
            # Report the process outcome. A verification provider interprets it in context.
            outcome = "failed" if result.timed_out or result.exit_code != 0 else "success"
            self._emit({"type": "tool", "name": name, "phase": "finished", "text": ""})
            return self._result(call, str(result), outcome)
        return self._finish_tool(call, result)

    async def _request_approval(
        self, name: str, details: str, *, tool_call_id: str, allow_all: bool = False,
    ) -> ApprovalDecision:
        owner = self._owner
        if owner.unattended:
            return "approved" if name == "apply_changes" else "denied"
        async with owner._approval_lock:
            if owner._closed or owner._steering:
                return "steered"
            if allow_all and owner._approve_all:
                return "approved"
            if self._assignment:
                details = f"{self._assignment.role} · @{self._assignment.id}\n{details}"
            owner._requester = self
            try:
                return await owner._ask(name, details, tool_call_id=tool_call_id, allow_all=allow_all)
            finally:
                owner._requester = owner

    async def _ask(
        self, name: str, details: str, *, tool_call_id: str, allow_all: bool,
    ) -> ApprovalDecision:
        approval_id = uuid4().hex
        revision = self._approval_revision
        decision = asyncio.get_running_loop().create_future()
        self._approval = approval_id, decision
        self._allow_all = allow_all and self._in_turn and self._sandbox_activity is None
        try:
            with self._stage("approval", name) as stage:
                self._status("approval")
                self._emit(
                    {"type": "approval_required", "approval_id": approval_id, "name": name, "details": details,
                     **({"allow_all": True} if self._allow_all else {})}
                )
                try:
                    async with asyncio.timeout(self._approval_timeout):
                        resolved = await decision
                    # The input loop can receive /approvals off before this
                    # coroutine resumes after accepting Approve all.
                    if (resolved == "approved" and self._allow_all and not self._approve_all
                            and revision != self._approval_revision):
                        resolved = "denied"
                except TimeoutError:
                    resolved = "expired"
                    self._error("Approval expired. The tool did not run.")
                    if self._on_approval_expired is not None:
                        try:
                            await self._on_approval_expired()
                        except Exception:
                            self._error("Could not confirm sandbox shutdown. AWS cleanup is still configured.")
                stage.outcome = "interrupted" if resolved in ("steered", "expired", "cancelled") else resolved
                self._record("approval_decision", {"name": name, "decision": resolved}, tool_call_id=tool_call_id)
                if self._sandbox_activity is not None and not self._command:
                    self._sandbox_activity(f"Approval {resolved}", f"Turn {self._turn_id} · {name} · {tool_call_id}")
                return resolved
        finally:
            self._approval = None
            self._allow_all = False
            if not self._closed:
                self._emit({"type": "approval_resolved", "approval_id": approval_id})

    @contextmanager
    def _stage(self, kind: StageKind, name: str | None = None) -> Iterator[_Stage]:
        stage_id = uuid4().hex
        event = {"type": "stage_started", "stage_id": stage_id, "kind": kind}
        if name is not None:
            event["name"] = name
        stage = _Stage()
        started_at = monotonic_ns()
        self._emit(event)
        try:
            yield stage
        except asyncio.CancelledError:
            stage.outcome = "interrupted"
            raise
        except Exception:
            stage.outcome = "failed"
            raise
        finally:
            self._emit({
                "type": "stage_finished",
                "stage_id": stage_id,
                "duration_ms": (monotonic_ns() - started_at) // 1_000_000,
                "outcome": stage.outcome,
            })

    @staticmethod
    def _arguments(call: ToolCallPart) -> dict[str, Any]:
        arguments = call.args
        if arguments is None:
            return {}
        if isinstance(arguments, str):
            arguments = json.loads(arguments)
        if not isinstance(arguments, dict):
            raise ValueError("Expected tool arguments as a JSON object.")
        return arguments

    @staticmethod
    def _result(call: ToolCallPart, content: str, outcome: ToolOutcome) -> ToolReturnPart:
        return ToolReturnPart(
            tool_name=call.tool_name,
            content=content,
            tool_call_id=call.tool_call_id,
            outcome=outcome,
        )

    def _record_tool_results(self, results: list[ToolReturnPart]) -> None:
        if results:
            self._fresh_results = True
            self._history.append(ModelRequest(parts=[*results]))
            self.show_context()

    def _finish_tool(
        self, call: ToolCallPart, result: str, outcome: ToolOutcome = "success"
    ) -> ToolReturnPart:
        if outcome == "failed":
            detail = result if len(result) <= 2000 else result[:2000] + "\n[Error truncated]"
            self._error(detail)
        self._emit({"type": "tool", "name": call.tool_name, "phase": "finished", "text": ""})
        return self._result(call, result, outcome)

    def _status(self, phase: str) -> None:
        self._emit({"type": "status", "phase": phase})

    def _message(self, role: str, text: str) -> None:
        if role == "assistant" and self._in_turn:
            self._report_argument_errors()
            self.result.message = text
        self._emit({"type": "message", "role": role, "text": text})

    def _report_argument_errors(self) -> None:
        for detail in self._argument_errors.values():
            self._error(detail)
        self._argument_errors.clear()

    def _error(self, message: str) -> None:
        if self._in_turn:
            self.result.message = message
        self._emit({"type": "error", "message": message})
