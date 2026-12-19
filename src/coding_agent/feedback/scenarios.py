"""Offline feedback scenarios built from real session and runtime components."""

import asyncio
import json
import sys
from pathlib import Path

from pydantic_ai.messages import ModelRequest, SystemPromptPart, ToolReturnPart

from ..context import prepare_request
from ..context.compaction import trim_results
from ..context.limits import ModelLimits
from ..context.project import ProjectContext
from ..microvm_runner import Runner
from .engine import FeedbackEngine
from .execution.processes import ProcessManager
from .formatting import summary, with_feedback
from .providers.review import ReviewProvider
from .providers.runtime import RuntimeTools
from .state import Check, CheckResult, Finding


async def deletion(root: Path):
    target = root / "test_auth.py"
    target.write_text("def test_auth():\n    assert login() == 401\n")
    engine = FeedbackEngine(root, providers=[ReviewProvider(root)])
    before = await engine.before_tool("bash", {})
    target.unlink()
    await engine.after_tool("bash", {}, before, "done")
    check, = await engine.dispatch("completion_requested")
    findings = engine.state.results[check].findings
    return {"detected_removed_test": any(f.code == "removed-test" for f in findings),
            "no_automatic_revert": not target.exists()}


async def api(root: Path):
    response = b"broken"

    async def reply(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + response)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    runtime = RuntimeTools(ProcessManager(root))
    try:
        async with await asyncio.start_server(reply, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            args = {"url": f"http://127.0.0.1:{port}/health", "expected_text": "ready"}
            first = json.loads(await runtime.prepare("verify_http", args).execute())
            response = b"ready"
            second = json.loads(await runtime.prepare("verify_http", args).execute())
        return {"wrong_body_failed": first["status"] == "failed", "correct_body_passed": second["status"] == "passed",
                "listener_closed": not server.is_serving()}
    finally:
        await runtime.close()


async def terminal(root: Path):
    runtime = RuntimeTools(ProcessManager(root))
    try:
        # Exercise keyboard input and the resulting rendered frame, not an echo of the key.
        outcomes = []
        for expected in ("wrong", "selected"):
            start = runtime.prepare("terminal", {
                "action": "start", "name": "picker", "expected_text": "ready",
                "argv": [sys.executable, "-I", "-c", f"print('ready'); input(); print('{expected}')"],
            })
            await start.execute()
            frame = await runtime.prepare("terminal", {
                "action": "interact", "name": "picker", "keys": "j\n", "expected_text": "selected",
            }).execute()
            outcomes.append(json.loads(frame)["status"])
            await runtime.prepare("terminal", {"action": "stop", "name": "picker"}).execute()
        return {"detected_bad_focus": outcomes == ["failed", "passed"], "terminal_stopped": not runtime.terminals}
    finally:
        await runtime.close()


async def compaction(root: Path):
    engine = FeedbackEngine(root)
    check = Check("tests", "suite", frozenset({"app.py"}))
    engine.state.finish(engine.state.begin(check), CheckResult("failed", (Finding("app.py", "Expected HTTP 401"),)))
    history = [ModelRequest(parts=[SystemPromptPart("fixture")])]
    history.extend(ModelRequest(parts=[ToolReturnPart("read", text, str(i))])
                   for i, text in enumerate(("A" * 3000, "notes", "recent")))
    shortened = trim_results(history)
    request = with_feedback(prepare_request(shortened, []), summary(engine))
    engine.state.change(["app.py"])
    return {"trimmed_old_logs": len(shortened[1].parts[0].content) < 3000,
            "retained_failure": "Expected HTTP 401" in request.messages[-1].parts[0].content,
            "new_edit_invalidated_evidence": "tests stale" in summary(engine)}


async def correction(root: Path):
    project = ProjectContext(root, ModelLimits())
    instruction = "Use Bun in this project"
    project.invoke(instruction)
    pending = project.memory.pending_count == 1 and not (root / ".cipher/memory").exists()

    async def approve(name, preview):
        return "approved" if name == "save_memory" and instruction in preview else "denied"

    await project.memory.review(approve)
    later = ProjectContext(root, ModelLimits())
    return {"applied_immediately": instruction in project.corrections.guidance(),
            "awaited_approval": pending, "available_next_session": instruction in later.index}


async def sandbox(root: Path):
    # Use the actual runner in a separate local directory. No AWS launch is implied.
    local = root / "answer"
    local.write_text("local")
    runner = Runner(root / "guest", None)
    try:
        await asyncio.to_thread(runner.initialize, "fixture", {"files": []})
        (runner.root / "answer").write_text("guest")
        args = {"name": "bash", "arguments": {"command": 'test "$(cat answer)" = guest'}}
        await asyncio.to_thread(runner.prepare, "fixture", "check", args)
        runner.execute("fixture", "check")
        async with asyncio.timeout(5):
            while (status := runner.status("fixture", "check"))["state"] == "running":
                await asyncio.sleep(.01)
        return {"guest_command_passed": status.get("exit_code") == 0, "host_untouched": local.read_text() == "local"}
    finally:
        if runner.session:
            await asyncio.to_thread(runner.session.close)


async def interruption(root: Path):
    manager = ProcessManager(root)
    runtime = RuntimeTools(manager)
    start = runtime.prepare("service", {
        "action": "start", "name": "fixture", "ready_text": "never",
        "argv": [sys.executable, "-I", "-c", "import time; time.sleep(10)"],
    })
    task = asyncio.create_task(start.execute())
    try:
        async with asyncio.timeout(3):
            while "fixture" not in runtime.services:
                if task.done():
                    await task
                    return {"service_started": False}
                await asyncio.sleep(.01)
        child = runtime.services["fixture"].process
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return {"check_cancelled": task.cancelled(), "child_terminated": child.returncode is not None,
                "handle_released": "fixture" not in runtime.services}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.close()


SCENARIOS = {
    "unexpected-deletion": deletion,
    "broken-api": api,
    "visual-interaction": terminal,
    "context-compaction": compaction,
    "human-correction": correction,
    "sandbox-execution": sandbox,
    "interrupted-check": interruption,
}
