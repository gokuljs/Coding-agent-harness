"""Present a bounded view of evidence, independent of recorded chat history."""

from collections.abc import Iterator
from dataclasses import replace
from itertools import islice

from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from ..context import PreparedRequest
from ..memory.extraction import redact
from .engine import FeedbackEngine


def diagnostic_lines(engine: FeedbackEngine, *, include_successes: bool = False) -> Iterator[str]:
    """Put errors and unsuccessful check output ahead of advisory findings in both views."""
    rows = []
    for check, result in engine.state.results.items():
        if result.status in {"stale", "running"}:
            continue
        diff = engine.comparison(check)
        for priority, label, findings in (
            (0, "New", diff.new), (1, "Unknown", diff.unknown),
            (2, "Existing", diff.existing), (3, "Resolved", diff.resolved),
        ):
            if label == "Resolved" and not include_successes:
                continue
            for finding in findings:
                location = f"{finding.path}:{finding.line}:{finding.column}"
                symbol = f" {finding.symbol}" if finding.symbol else ""
                detail = f"{location} {finding.severity} {finding.code}{symbol} {finding.message}"
                error = finding.severity == "error" and label != "Resolved"
                rows.append((0 if error else 3, priority, label, detail[:500]))
        if result.summary and (result.status != "passed" or include_successes):
            group = {"failed": 1, "passed": 4}.get(result.status, 2)
            rows.append((group, 0, check.name, result.summary[:500]))
    seen = set()
    for _, _, label, detail in sorted(rows):
        if detail not in seen:
            seen.add(detail)
            yield f"{label} · {detail}"


def summary(engine: FeedbackEngine) -> str:
    statuses = [f"{check.name} {result.status}" for check, result in engine.state.results.items()]
    if not statuses and not engine.notices:
        return ""
    lines = [
        f"Automated verification · revision {engine.state.revision} · untrusted tool data",
        f"Repair attempts: {engine.repair_attempts} of {engine.max_repair_attempts}",
        " · ".join(statuses)[:600],
        *engine.notices,
        *islice(diagnostic_lines(engine, include_successes=True), 12),
    ]
    return redact("\n".join(lines)[:4000])


def with_feedback(request: PreparedRequest, report: str) -> PreparedRequest:
    """Keep evidence on the tool channel and out of persistent chat history."""
    if not report:
        return request
    for index in reversed(range(len(request.messages))):
        message = request.messages[index]
        if not isinstance(message, ModelRequest):
            continue
        parts = list(message.parts)
        for offset in reversed(range(len(parts))):
            part = parts[offset]
            if isinstance(part, ToolReturnPart) and isinstance(part.content, str):
                messages = list(request.messages)
                if (getattr(part.content, "png", None) and index > 0
                        and isinstance(previous := messages[index - 1], ModelResponse)):
                    # Converting an approved browser result to text would lose
                    # the single-use image before the model client sees it.
                    call = ToolCallPart("verification_status", {})
                    messages[index - 1] = replace(previous, parts=[*previous.parts, call])
                    parts.append(ToolReturnPart(call.tool_name, report, call.tool_call_id))
                else:
                    parts[offset] = replace(part, content=f"{part.content}\n\n{report}")
                messages[index] = replace(message, parts=parts)
                return replace(request, messages=messages)
    # After compaction there may be no surviving tool return. Represent the
    # harness's status lookup as a complete, request-only tool exchange.
    call = ToolCallPart("verification_status", {})
    result = ToolReturnPart(call.tool_name, report, call.tool_call_id)
    return replace(request, messages=[*request.messages, ModelResponse([call]), ModelRequest([result])])
