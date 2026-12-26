"""Run one autonomous prompt without a terminal transport."""

import asyncio
import json
import sys
from dataclasses import asdict, dataclass, field
from time import monotonic
from uuid import uuid4

from .microvm import MicroVMTools
from .providers import ProviderConfigurationError, configured_model
from .sandbox_status import monitor_sandboxes
from .sessions import SessionError, open_session
from .telemetry import Invocation
from .trace_payloads import _mask_text
from .worker import configured_tools, create_session, session_trace


@dataclass
class RunResult:
    session_id: str | None = None
    session_saved: bool = False
    pending_changes: bool = False
    run_id: str = field(default_factory=lambda: uuid4().hex)
    execution: str = ""
    provider: str = ""
    model: str = ""
    status: str = "failed"
    result: str = ""
    verification: str = "not_required"
    files_modified: int = 0
    applied_files: list[str] = field(default_factory=list)
    tokens: int = 0
    cost_usd: float | None = None
    infrastructure_cost_usd: float | None = None
    duration_ms: int = 0

    def fail(self, message):
        self.status = "failed"
        self.result = f"{self.result}\n{message}".strip()

    def finish(self, turn):
        self.files_modified = turn.files_modified
        self.applied_files = [_mask_text(path) for path in turn.applied_files]
        self.result = _mask_text(turn.message)
        self.verification = turn.verification
        if turn.outcome == "completed":
            self.status = "completed"
        elif turn.error_type == "VerificationIncomplete":
            self.status = "unverified" if turn.verification == "unverified" else "verification_failed"
        elif turn.error_type in {"BudgetExceeded", "ModelCallLimitReached"}:
            self.status = "budget_exhausted"
        elif turn.error_type in {"TaskBlocked", "PublicationFailed"}:
            self.status = "blocked"

    @property
    def exit_code(self):
        return {"completed": 0, "failed": 1, "invalid": 2, "verification_failed": 3,
                "unverified": 3, "budget_exhausted": 4, "blocked": 5, "interrupted": 130}[self.status]


class Output:
    # Never forward the worker protocol directly. It includes prompts, tool
    # results, command arguments and private verification output.
    fields = {
        "started": ("provider", "model", "execution"),
        "tool": ("name", "phase"),
        "agent": ("id", "role", "status"),
        "verification": ("name", "status", "duration_ms", "repairs"),
        "repair": ("attempt",),
    }

    def __init__(self, mode, result):
        self.mode = mode
        self.result = result

    def emit(self, event):
        kind = event["type"]
        if kind == "warning":
            print(_mask_text(event["message"]), file=sys.stderr)
        elif self.mode == "stream-json" and kind in self.fields:
            fields = {key: event[key] for key in self.fields[kind] if key in event}
            print(json.dumps({"type": kind, "session_id": self.result.session_id,
                              "run_id": self.result.run_id, **fields}), flush=True)
        elif self.mode == "text":
            if kind == "started":
                print(f"Starting {event['provider']}/{event['model']} · {event['execution']}", flush=True)
            elif kind == "tool" and event["phase"] == "started":
                print(f"Running {event['name']}…", flush=True)
            elif kind == "agent":
                print(f"{event['id']} · {event['status']}", flush=True)
            elif kind == "verification":
                print(f"Check {event['name']} · {event['status']}", flush=True)
            elif kind == "repair":
                print(f"Repair attempt {event['attempt']}", flush=True)

    def finish(self):
        result = self.result
        if self.mode == "text":
            print(result.result)
            for path in result.applied_files:
                print(f"Applied {path!r}")
            print(f"{result.status} · {result.files_modified} files changed · verification {result.verification}")
            if result.session_saved:
                print(f"Session ID: {result.session_id}")
        else:
            data = asdict(result)
            if self.mode == "stream-json":
                data["type"] = "completed" if result.exit_code == 0 else "failed"
            print(json.dumps(data), flush=True)
        return result.exit_code


async def _execute(prompt, model, tools, settings, result, trace, emit, saved):
    remote = tools if isinstance(tools, MicroVMTools) else None
    with monitor_sandboxes(emit):
        session = create_session(model, tools, emit, trace=trace, unattended=True,
                                 activity=lambda label, detail: None)
        ready = False
        try:
            try:
                session.enable_supervision(settings)
            except ValueError as error:
                raise ProviderConfigurationError(str(error)) from error
            saved.data.restore(session)
            session.restore_proposal(saved.id, before_proposal=saved.ensure_started)
            ready = True
            if session.proposal:
                result.status = "blocked"
                result.result = "This conversation has unapplied changes."
            else:
                result.finish(await session.run_prompt(prompt))
            if session.proposal:
                result.pending_changes = True
                result.result += f"\nReview saved changes with cipher --resume {saved.id} and /apply."
        finally:
            for resource, label in ((session, "session cleanup"), (remote, "MicroVM shutdown")):
                if resource is None:
                    continue
                try:
                    await resource.close()
                except Exception:
                    result.fail(f"Could not confirm {label}.")
            if ready:
                usage = session._supervisor.spending.prompt_totals()
                result.tokens = usage["tokens"]
                result.cost_usd = usage["model_cost"]
                result.infrastructure_cost_usd = usage["infrastructure_cost"]
                try:
                    saved.save(session)
                    result.session_saved = True
                except Exception:
                    result.fail("Could not save this run to the session.")


def run_task(args, load_settings):
    start = monotonic()
    result = RunResult()
    output = Output(args.output, result)
    try:
        settings = load_settings()
        if not args.prompt.strip():
            raise ProviderConfigurationError("Enter a nonempty prompt.")
        with open_session(settings, resume=args.resume, workspace=args.workspace, execution=args.execution,
                          provider=args.provider, model=args.model, isolated=True) as saved:
            result.session_id = saved.id
            result.provider = _mask_text(saved.data.provider)
            result.model = _mask_text(saved.data.model)
            result.execution = saved.data.execution
            workspace = saved.data.workspace
            model = configured_model(settings)
            try:
                tools = configured_tools(workspace, result.execution, settings, activity=None)
                if isinstance(tools, MicroVMTools):
                    tools.original_workspace = saved.data.original_workspace or saved.data.workspace
                    tools.require_trusted_image()
            except ValueError as error:
                raise ProviderConfigurationError(str(error)) from error
            output.emit({"type": "started", "provider": result.provider, "model": result.model,
                         "execution": result.execution})
            invocation = Invocation(result.run_id, "cli", result.execution, args.resume is not None)
            with session_trace(result.session_id, settings, output.emit, invocation) as trace:
                asyncio.run(_execute(args.prompt, model, tools, settings, result, trace, output.emit, saved))
    except (ProviderConfigurationError, SessionError) as error:
        result.status, result.result = "invalid", _mask_text(str(error))
    except KeyboardInterrupt:
        result.status, result.result = "interrupted", "Run interrupted."
    except Exception as error:
        result.status, result.result = "failed", f"Run failed ({type(error).__name__})."
    result.duration_ms = int((monotonic() - start) * 1000)
    return output.finish()
