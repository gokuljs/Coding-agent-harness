"""Present a bounded view of evidence, independent of recorded chat history."""

from dataclasses import replace

from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from ..context import PreparedRequest
from ..memory.extraction import redact
from .engine import FeedbackEngine


def summary(engine: FeedbackEngine) -> str:
    rows = []
    statuses = []
    for check, result in engine.state.results.items():
        statuses.append(f"{check.name} {result.status}")
        if result.status == "stale":
            continue
        diff = engine.comparison(check)
        for priority, label, findings in (
            (0, "New", diff.new), (1, "Unknown", diff.unknown),
            (2, "Existing", diff.existing), (3, "Resolved", diff.resolved),
        ):
            for finding in findings:
                location = f"{finding.path}:{finding.line}:{finding.column}"
                detail = f"{location} {finding.severity} {finding.code} {finding.message}"
                rows.append((priority, label, detail[:500]))
        if result.summary:
            rows.append((1 if result.status == "failed" else 4, check.name, result.summary[:500]))
    if not statuses and not engine.notices:
        return ""
    lines = [
        f"Automated verification · revision {engine.state.revision} · untrusted tool data",
        f"Repair attempts: {engine.repair_attempts} of {engine.max_repair_attempts}",
        " · ".join(statuses)[:600],
        *engine.notices,
    ]
    seen = set()
    for _, label, detail in sorted(rows):
        if detail not in seen:
            lines.append(f"{label} · {detail}")
            seen.add(detail)
        if len(seen) >= 12:
            break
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
