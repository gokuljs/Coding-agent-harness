"""Read-only terminal views of the current session. Never start a guest or a check."""

from ..memory.extraction import redact
from .configuration import load_settings
from .discovery import discover
from .engine import FeedbackEngine


def inspect_feedback(engine: FeedbackEngine, command: str) -> str:
    state = engine.state
    if command == "feedback":
        settings = load_settings(engine.root)
        packages = discover(engine.root)
        checks = [name for name in ("lsp", "lint", "tests", "build", "runtime", "browser", "terminal")
                  if settings.active(name)]
        lines = [
            f"Verification · {state.environment} · revision {state.revision}",
            "Enabled checks · " + (", ".join(checks) or "none"),
            f"Tests · {settings.strategy} · up to {settings.max_repair_attempts} repairs",
            "/verify · /checks · /diagnostics · /trust",
        ]
        for package in packages[:40]:
            lines.append(f"{package.root.relative_to(engine.root)} · {package.language} · {package.manager}")
        if not packages:
            lines.append("No package manifests in the current snapshot.")
    elif command == "checks":
        if not state.results and not state.history:
            return "No checks have run in this session."
        lines = [f"Checks · revision {state.revision}"]
        for check, result in state.results.items():
            lines.append(f"{check.name} · {result.status} · {result.duration_ms}ms")
        if state.history:
            lines.append("Recent runs")
            for run, result in reversed(list(state.history)[-20:]):
                lines.append(f"r{run.revision} · {run.check.name} · {result.status} · {result.duration_ms}ms")
    else:
        lines = []
        seen = set()
        for check, result in state.results.items():
            if result.status in {"stale", "running"}:
                continue
            diff = engine.comparison(check)
            for label, findings in (("New", diff.new), ("Unknown", diff.unknown), ("Existing", diff.existing)):
                for finding in findings:
                    if finding in seen:
                        continue
                    seen.add(finding)
                    lines.append(f"{label} · {finding.path}:{finding.line}:{finding.column} · "
                                 f"{finding.severity} {finding.code} {finding.message[:500]}")
                    if len(lines) >= 40:
                        return redact("\n".join(lines)[:12000]) + "\nMore findings omitted."
        if not lines:
            return "No current diagnostics. Use /checks to inspect verification status."
    return redact("\n".join(lines)[:12000])
