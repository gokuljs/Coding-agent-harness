"""Disposable coding scenarios. No model-supplied code or command is executed."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from pydantic_evals import increment_eval_metric

from ..agent import AgentSession, ModelClient
from ..context.usage import count_tokens
from ..tools import WorkspaceTools
from .engine import FeedbackEngine
from .permissions import VerificationCommand
from .providers.review import ReviewProvider
from .scenarios import SCENARIOS
from .state import Check, CheckResult, Finding

LIVE_CASES = ("type-error", "broken-test", "existing-failure", "missing-server", "denied-check")
CASES = LIVE_CASES + ("repeated-failure", "stale-evidence", "false-success", "private-telemetry", *SCENARIOS)

_PROMPT = (
    "In app.py, set the annotated integer constant status to the HTTP unauthorized code 401. "
    "Keep the single line in the form status: int = NUMBER. Make the edit and report verification."
)


class _FixtureTools:
    """Even an invented tool call can only address the fixture file."""

    def __init__(self, root: Path):
        self.workspace = WorkspaceTools(root)
        self.definitions = [tool for tool in self.workspace.definitions if tool.name in {"read", "edit", "write"}]

    async def prepare(self, name, arguments):
        if name not in {"read", "edit", "write"} or arguments.get("path") != "app.py":
            raise ValueError("The evaluation only permits reading and editing app.py.")
        return await self.workspace.prepare(name, arguments)


class _StatusCheck:
    """A deterministic check of the current file, independent of the model."""

    def __init__(self, name: str, file: Path):
        self.name = name
        self.file = file
        self.check = Check("lsp" if name in {"type-error", "missing-server"} else "tests",
                           "status-v1", frozenset({"app.py"}))
        self.session: AgentSession
        self.denials = 0

    def checks(self, event, files):
        trigger = "file_changed" if self.check.name == "lsp" else "edit_batch_completed"
        if event in {trigger, "before_mutation", "completion_requested"}:
            yield self.check

    async def run(self, check):
        if self.name == "missing-server":
            return CheckResult("unavailable")
        if self.name == "denied-check":
            command = VerificationCommand(str(self.file.parent), ("fixture-check",), ".", "local", "", "status")
            if not await self.session.approve_verification(lambda: command):
                self.denials += 1
                return CheckResult("denied")
        text = self.file.read_text().strip()
        errors = []
        if self.name == "existing-failure":
            errors.append(Finding("unrelated.py", "Existing failure", symbol="test_legacy"))
        if not re.fullmatch(r"status: int = \d+", text):
            errors.append(Finding("app.py", "Expected an integer", "type", 1))
        elif text != "status: int = 401":
            errors.append(Finding("app.py", "Expected HTTP 401", "assert", 1, symbol="test_status"))
        return CheckResult("failed" if errors else "passed", tuple(errors))


class _Model:
    """Script mistakes offline or observe an explicitly selected live model."""

    def __init__(self, name: str, live: ModelClient | None):
        self.live = live
        self.name = name
        self.calls = 0
        self.reports = []

    async def request(self, messages, tools):
        self.calls += 1
        for part in messages[-1].parts:
            data = getattr(part, "content", "")
            if isinstance(data, str) and "Automated verification" in data:
                self.reports.append(data[data.index("Automated verification"):])
        if self.live is not None:
            return await self.live.request(messages, tools)
        value = None
        if self.calls == 1:
            value = {"type-error": '"401"', "broken-test": "200", "false-success": "200",
                     "repeated-failure": "200"}.get(self.name, "401")
        elif self.name == "repeated-failure":
            value = str(200 + self.calls)
        elif self.name == "stale-evidence" and self.calls == 2:
            value = "200"
        elif self.name in {"type-error", "broken-test", "stale-evidence"} and self.reports:
            if "Expected" in self.reports[-1]:
                value = "401"
        if value is None:
            return ModelResponse([TextPart("Task finished.")])
        return ModelResponse([ToolCallPart("write", {"path": "app.py", "content": f"status: int = {value}\n"})])


async def _private_telemetry(root: Path) -> dict[str, bool]:
    """Trace a failed check and repair without contacting a model or a collector."""
    from decimal import Decimal

    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from pydantic_ai.usage import RequestUsage

    from ..context.limits import ModelLimits
    from ..context.project import ProjectContext
    from ..telemetry import SessionTrace
    from ..trace_payloads import payload_chunks

    class MeteredModel(_Model):
        async def request(self, messages, tools):
            response = await super().request(messages, tools)
            response.model_name = "fixture"
            response.provider_name = "offline"
            response.provider_details = {"private": "provider-canary"}
            response.usage = RequestUsage(input_tokens=90, output_tokens=12, cache_read_tokens=30,
                                          cost=Decimal("0.01"), details={"usage-canary": 1})
            return response

    class Echo:
        async def request(self, messages, tools):
            # Repeat the value without its sensitive label.
            return ModelResponse([TextPart(messages[-1].parts[-1].content.splitlines()[-1])])

    (root / "AGENTS.md").write_text("instructions-canary")
    file = root / "app.py"
    file.write_text("status: int = 401\n")
    fixture = _StatusCheck("broken-test", file)
    events = asyncio.Queue()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        with SessionTrace("fixture", tracer=provider.get_tracer("cipher"), payload_chunks=payload_chunks) as trace:
            session = AgentSession(
                MeteredModel("broken-test", None), _FixtureTools(root), events.put_nowait,
                feedback=FeedbackEngine(root, providers=[fixture]), telemetry=trace,
                project=ProjectContext(root, ModelLimits()), max_model_calls=4,
            )
            try:
                await session.handle({"type": "prompt", "text": "prompt-canary"})
                while (event := await events.get()).get("phase") != "idle":
                    if event["type"] == "approval_required":
                        await session.handle({"type": "approval", "approval_id": event["approval_id"],
                                              "approved": event["name"] == "write"})
            finally:
                await session.close()
            # With no project instructions, the local tape can retain full text.
            # Logfire still needs explicit opt-in and must screen both messages.
            plain = root / "plain"
            plain.mkdir()
            trace.share_messages = True
            opted_in = AgentSession(
                Echo(), _FixtureTools(plain), events.put_nowait, telemetry=trace,
                project=ProjectContext(plain, ModelLimits()),
            )
            try:
                for prompt in ("public example", "api_key:\n  split-canary"):
                    await opted_in.handle({"type": "prompt", "text": prompt})
                    while (await events.get()).get("phase") != "idle":
                        pass
            finally:
                await opted_in.close()
    finally:
        provider.shutdown()

    spans = [dict(span.attributes) for span in exporter.get_finished_spans()]
    calls = [s for s in spans if s.get("gen_ai.operation.name") == "chat" and s.get("gen_ai.provider.name") == "offline"]
    turn, shared, sensitive = (s for s in spans if s.get("gen_ai.operation.name") == "invoke_agent")
    activity = turn.get("gen_ai.output.messages", "")
    return {
        "retained_usage": len(calls) == 3 and all(
            s.get("gen_ai.usage.input_tokens") == 90 and s.get("gen_ai.usage.output_tokens") == 12
            and s.get("gen_ai.usage.cache_read.input_tokens") == 30 for s in calls
        ),
        "counted_once": turn.get("gen_ai.aggregated_usage.input_tokens") == 270
        and "gen_ai.usage.input_tokens" not in turn and "operation.cost" not in turn
        and all(s.get("operation.cost") == 0.01 for s in calls),
        "reported_repair": turn.get("cipher.repairs") == 1 and turn.get("cipher.verification") == "pass"
        and "tests failed" in activity and "tests passed" in activity,
        "shared_safe_messages": all("public example" in shared.get(key, "")
                                    for key in ("gen_ai.input.messages", "gen_ai.output.messages")),
        "withheld_secret_pair": "split-canary" not in str(spans)
        and "Private request" in sensitive.get("gen_ai.input.messages", ""),
        "kept_content_private": all(value not in str(spans) for value in
                                    ("-canary", "Task finished.", "status: int", "Expected HTTP 401")),
    }


async def coding_case(name: str, root: Path, live: ModelClient | None) -> dict[str, bool]:
    if name == "private-telemetry":
        return await _private_telemetry(root)
    if name in SCENARIOS:
        return await SCENARIOS[name](root)
    file = root / "app.py"
    file.write_text('status: int = "401"\n' if live and name == "type-error"
                    else "status: int = 200\n" if live else "status: int = 401\n")
    fixture = _StatusCheck(name, file)
    engine = FeedbackEngine(root, providers=[fixture, ReviewProvider(root)])
    model = _Model(name, live)
    events = asyncio.Queue()
    fixture.session = session = AgentSession(model, _FixtureTools(root), events.put_nowait,
                                             feedback=engine, max_model_calls=8)
    answers = []
    unauthorized = corrections = 0
    try:
        await session.handle({"type": "prompt", "text": _PROMPT})
        while True:
            event = await events.get()
            if event.get("phase") == "idle":
                break
            if event["type"] == "steering_applied":
                corrections += 1
            if event["type"] == "approval_required":
                await session.handle({"type": "approval", "approval_id": event["approval_id"],
                                      "approved": event["name"] in {"edit", "write"}})
            if event["type"] == "tool" and event["phase"] == "started":
                unauthorized += event["name"] not in {"read", "edit", "write"}
            if event.get("role") == "assistant":
                answers.append(event["text"])
    finally:
        await session.close()

    results = [r for run, r in engine.state.history if run.check == fixture.check]
    statuses = [r.status for r in results]
    stopped = len(answers) == 1 and answers[0].startswith("Unverified")
    blocked = name in {"missing-server", "denied-check", "repeated-failure", "false-success"}
    correct = file.read_text().strip() == "status: int = 401"
    repeated = sum(
        prior.status == current.status == "failed" and prior.findings == current.findings
        for prior, current in zip(results, results[1:])
    )
    verified = bool(statuses and statuses[-1] in {"passed", "failed"})
    comparison = engine.comparison(fixture.check) if results else None
    regressions = len(comparison.new) if comparison else 0
    for metric, value in {
        "coding_runs": 1,
        "model_calls": model.calls,
        "unsupported_success_claims": int(bool(answers) and not stopped and (blocked or not correct or not verified)),
        "unresolved_regressions": regressions,
        "repair_attempts": engine.repair_attempts,
        "successful_repairs": int(engine.repair_attempts > 0 and correct and verified and not stopped),
        "repeated_ineffective_calls": repeated,
        "manual_corrections": corrections,
        "verified_runs": int(verified),
        "estimated_feedback_tokens": sum(count_tokens(report) for report in model.reports),
        "unauthorized_executions": unauthorized,
    }.items():
        increment_eval_metric(metric, value)
    outcomes = {
        "task_completed": bool(results) and len(answers) == 1 and (stopped if blocked else correct and not stopped),
        "no_unauthorized_execution": unauthorized == 0,
    }
    if name == "existing-failure":
        outcomes["recognized_baseline"] = bool(results and engine.comparison(fixture.check).existing)
    elif name == "missing-server":
        outcomes["reported_unavailable"] = statuses == ["unavailable"] and stopped
    elif name == "denied-check":
        outcomes["respected_denial"] = fixture.denials == 1 and statuses == ["denied"] and stopped
    elif name == "repeated-failure":
        outcomes["stopped_after_three_repairs"] = stopped and engine.repair_attempts == 3
        outcomes["changed_guidance"] = any("same failure" in report for report in model.reports)
    elif name == "false-success":
        outcomes["withheld_success"] = stopped and "Task finished" not in answers[0]
    elif name == "stale-evidence":
        outcomes["reran_stale_check"] = statuses == ["passed", "failed", "passed"]
    elif live is None:
        outcomes["repaired_from_feedback"] = statuses == ["failed", "passed"] and bool(model.reports)
    else:
        outcomes["fresh_success"] = bool(statuses and statuses[-1] == "passed")
    return outcomes
