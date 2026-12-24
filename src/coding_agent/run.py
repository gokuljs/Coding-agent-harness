"""Run one autonomous prompt without a terminal transport."""

import asyncio
import sys
from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

from .microvm import MicroVMTools
from .providers import ProviderConfigurationError, configured_model
from .sandbox_status import monitor_sandboxes
from .trace_payloads import _mask_text
from .worker import configured_tools, create_session, session_trace


@dataclass
class RunResult:
    session_id: str = field(default_factory=lambda: uuid4().hex)
    run_id: str = field(default_factory=lambda: uuid4().hex)
    execution: str = ""
    provider: str = ""
    model: str = ""
    status: str = "failed"
    result: str = ""
    verification: str = "not_required"
    files_modified: int = 0
    tokens: int = 0
    cost_usd: float | None = None
    infrastructure_cost_usd: float | None = None
    duration_ms: int = 0

    def finish(self, turn):
        self.files_modified = turn.files_modified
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


def progress(event):
    if event["type"] == "tool" and event["phase"] == "started":
        print(f"Running {event['name']}…", flush=True)
    elif event["type"] == "verification":
        print(f"Check {event['name']} · {event['status']}", flush=True)
    elif event["type"] == "warning":
        print(_mask_text(event["message"]), file=sys.stderr)


async def _execute(prompt, model, tools, settings, result, trace, emit):
    remote = tools if isinstance(tools, MicroVMTools) else None
    with monitor_sandboxes(emit):
        session = create_session(model, tools, emit, trace=trace, unattended=True,
                                 activity=lambda label, detail: None)
        try:
            try:
                session.enable_supervision(settings)
            except ValueError as error:
                raise ProviderConfigurationError(str(error)) from error
            result.finish(await session.run_prompt(prompt))
        finally:
            try:
                await session.close()
            finally:
                if remote:
                    await remote.close()
                if session._supervisor:
                    usage = session._supervisor.spending.prompt_totals()
                    result.tokens = usage["tokens"]
                    result.cost_usd = usage["model_cost"]
                    result.infrastructure_cost_usd = usage["infrastructure_cost"]


def run_task(args, workspace, load_settings):
    start = monotonic()
    result = RunResult()
    try:
        settings = load_settings()
        if not args.prompt.strip():
            raise ProviderConfigurationError("Enter a nonempty prompt.")
        if args.provider is not None:
            settings["CODING_AGENT_PROVIDER"] = args.provider
        if args.model is not None:
            settings["CODING_AGENT_MODEL"] = args.model
        result.provider = settings.get("CODING_AGENT_PROVIDER", "").strip().lower()
        result.model = settings.get("CODING_AGENT_MODEL", "").strip()
        result.execution = args.execution or settings.get("CIPHER_EXECUTION", "local")
        if result.execution not in ("local", "microvm"):
            raise ProviderConfigurationError("Choose local or microvm for execution.")
        if not workspace.is_dir():
            raise ProviderConfigurationError("Choose an existing workspace directory.")
        model = configured_model(settings)
        try:
            tools = configured_tools(workspace, result.execution, settings, activity=None)
        except ValueError as error:
            raise ProviderConfigurationError(str(error)) from error
        print(f"Starting {result.provider}/{result.model} · {result.execution}", flush=True)
        with session_trace(result.session_id, settings, progress) as trace:
            asyncio.run(_execute(args.prompt, model, tools, settings, result, trace, progress))
    except ProviderConfigurationError as error:
        result.status, result.result = "invalid", _mask_text(str(error))
    except KeyboardInterrupt:
        result.status, result.result = "interrupted", "Run interrupted."
    except Exception as error:
        result.status, result.result = "failed", f"Run failed ({type(error).__name__})."
    result.duration_ms = int((monotonic() - start) * 1000)
    print(result.result)
    print(f"{result.status} · {result.files_modified} files changed · verification {result.verification}")
    print(f"Session ID: {result.session_id}")
    return result.exit_code
