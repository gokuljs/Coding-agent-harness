"""Rerun checks against one exact combined candidate, outside the live chat's evidence."""

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

from .feedback.changes import snapshot
from .feedback.engine import FeedbackEngine
from .feedback.session import VerificationSession
from .feedback.verification import assess
from .local_actions import _blocking
from .microvm import MicroVMTools
from .microvm_workspace import collect_workspace, decode_manifest, exportable, path_parts
from .trace_payloads import _mask_text


async def _sync_fork(session, guest, access, target):
    """Send only changed text to the disposable guest fork. Never mutate the live guest."""
    await guest._commands_ready()
    current = decode_manifest(await guest.snapshot_files())
    for path in sorted(current.keys() | target.keys()):
        old, new = current.get(path), target.get(path)
        if old == new:
            continue
        if any(entry and entry.kind != "file" for entry in (old, new)):
            return False
        name = "delete" if new is None else "write"
        args = {"path": path}
        if new is not None:
            if b"\0" in new.data or new.mode != (old.mode if old else 0o644):
                return False
            args["content"] = new.data.decode()
        access.check()
        tool = await guest.prepare(name, args)
        if not tool.approval:
            return False
        decision = await session._request_approval(
            name, "Prepare a temporary AWS copy for merge checks.\n" + _mask_text(tool.approval),
            tool_call_id=uuid4().hex,
        )
        if decision != "approved":
            return False
        access.check()
        await tool.execute()
    return decode_manifest(await guest.snapshot_files()) == target


async def _verify(session, saved, workspace, paths, remote):
    async with AsyncExitStack() as resources:
        guest = access = target = None
        if remote:
            if (remote is not session._tools or remote.root != saved.data.workspace
                    or remote.original_workspace != saved.data.original_workspace):
                return False
            access = remote.upload_access()
            access.check()
        original = await _blocking(snapshot, workspace)
        if remote:
            target = decode_manifest(await _blocking(collect_workspace, workspace))
            if any((workspace / path).exists() and path not in target for path in paths):
                return False
            access.check()
            await remote._commands_ready()
            guest = await remote.fork_workspace()
            resources.push_async_callback(guest.discard_workspace)
            if not await _sync_fork(session, guest, access, target):
                return False

        async def approve(command):
            if access:
                access.check()
            if not await session.approve_verification(command):
                return False
            if access:
                access.check()
                if decode_manifest(await guest.snapshot_files()) != target:
                    return False
            return not session._closed and await _blocking(snapshot, workspace) == original

        engine = FeedbackEngine(workspace, saved.data.execution)
        checks = VerificationSession(engine, approve, guest)
        resources.push_async_callback(checks.close)
        resources.push_async_callback(engine.close)

        def report(run, result):
            session._send({"type": "verification", "name": run.check.name.partition(":")[0],
                           "status": result.status, "duration_ms": result.duration_ms, "existing": 0, "repairs": 0})
            session._trace(lambda t: t.observe("check_result", session._check_metrics(engine, run, result)))

        engine.on_result = report
        engine.state.change(paths)
        selected = await engine.verify(paths)
        # A document-only verdict or an advisory review alone cannot authorize publication.
        required = {check for check in selected if check.required}
        if not required or assess(engine, selected).action != "pass":
            return False
        if any(engine.state.results[check].status != "passed" for check in required):
            return False
        if guest:
            access.check()
            if (decode_manifest(checks.observed_files or []) != target
                    or decode_manifest(await guest.snapshot_files()) != target):
                return False
        return not session._closed and await _blocking(snapshot, workspace) == original


async def verify_candidate(session, settings, saved, workspace: Path, paths: list[str]) -> bool:
    """Use the session's live execution policy. Never substitute local tools for AWS."""
    remote = session.verification.remote
    mode = saved.data.execution
    if (session._closed or session._in_turn or not paths or mode not in ("local", "microvm")
            or (mode == "microvm") != isinstance(remote, MicroVMTools)
            or (mode == "local" and (remote or isinstance(session._tools, MicroVMTools)))
            or workspace.resolve() != workspace or workspace in (saved.data.workspace, saved.data.original_workspace)):
        return False
    passed = False
    outcome = "failed"
    session._trace(lambda t: t.start_turn("Verify the combined session changes before merging."))
    try:
        if not all(exportable(path_parts(path)) for path in paths):
            return False
        passed = await _verify(session, saved, workspace, paths, remote)
        if passed:
            outcome = "completed"
        return passed
    except asyncio.CancelledError:
        outcome = "interrupted"
        raise
    except (OSError, RuntimeError, ValueError):
        return False
    finally:
        session._trace(lambda t: t.observe("verdict", {"status": "pass" if passed else "blocked", "repairs": 0}))
        session._trace(lambda t: t.finish_turn(outcome))
        if remote and session._supervisor:
            session._supervisor.usage()
