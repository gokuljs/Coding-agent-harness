"""Drive a single worker's local integration while stdin stays available for approval."""

import asyncio
from uuid import uuid4

from .integration import Result, integrate
from .merge_checks import verify_candidate
from .resolution import resolve_conflicts
from .sessions import SessionError

RETRY_SECONDS = 3.0


class MergeQueue:
    def __init__(self, session, saved, settings, emit, checkpoint):
        self.session = session
        self.saved = saved
        self.settings = settings
        self.emit = emit
        self.checkpoint = checkpoint
        self.task = self.timer = self.last = None
        self.closed = False

    def report(self, state, message):
        if self.closed or self.last == (state, message):
            return
        self.last = state, message
        self.emit({"type": "merge_state", "state": state, "message": message})

    def idle(self, *, manual=False):
        if self.closed or self.task:
            return
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.session._task or self.session._command or self.session._approval:
            if manual:
                self.emit({"type": "error", "message": "Wait for the current task before using /merge."})
            return
        data = self.saved.data
        if (not getattr(data, "checkout", None) or data.checkout == data.original_checkout
                or not (data.publications or data.pending_commit)):
            if manual:
                self.emit({"type": "warning", "message": "No pending session changes to merge."})
            return
        if not all(change.verified for change in data.publications.values()):
            data.integration = "blocked"
            self.checkpoint()
            self.report("blocked", "Only verified session edits can merge. Review this worktree manually.")
            return
        if not manual and data.integration in ("denied", "blocked"):
            if not self.last:
                self.report(data.integration, "Session changes are still separate. Use /merge to retry.")
            return
        # Give input already waiting at startup precedence over a resumed merge.
        self.timer = asyncio.get_running_loop().call_later(0 if manual else 0.1, self.start)

    def start(self):
        self.timer = None
        if self.closed or self.task or self.session._task or self.session._command or self.session._approval:
            return
        self.task = asyncio.create_task(self.run())
        self.task.add_done_callback(self.finished)

    def finished(self, task):
        # A cancellation delivered before run() starts skips its finally block.
        if task.cancelled() and task is self.task:
            self.task = None
            self.saved.data.integration = "blocked"
            self.checkpoint()
            self.report("blocked", "Merge paused. Use /merge to retry.")

    def checking(self):
        self.report("checking", "Checking the combined changes before a local merge. Use /cancel to stop.")
        self.emit({"type": "status", "phase": "tool"})

    async def verify(self, workspace, paths):
        self.checking()
        return await verify_candidate(self.session, self.settings, self.saved, workspace, paths)

    async def resolve(self, workspace, paths):
        self.checking()
        return await resolve_conflicts(self.session, workspace, paths)

    async def approve(self, preview):
        decision = await self.session._request_approval("merge_conflict", preview, tool_call_id=uuid4().hex)
        return decision == "approved"

    async def run(self):
        try:
            self.saved.set_busy(True)
            result = await integrate(self.saved, self.verify, self.resolve, self.approve)
        except asyncio.CancelledError:
            if self.saved.data.integration == "integrated":
                result = Result("integrated", "The local merge finished before cancellation.")
            else:
                result = Result("blocked", "Merge stopped. The session worktree is still available.")
        except SessionError as error:
            result = Result("waiting", str(error))
        except Exception:
            # Arbitrary check and model errors may include secret input.
            result = Result("blocked", "Could not complete the local merge. Review the session worktree.")
        finally:
            self.saved.set_busy(False)
            self.task = None
        if result.status in ("blocked", "denied"):
            self.saved.data.integration = result.status
            result = Result(result.status, result.message + " Use /merge to retry.")
        if result.status != "waiting" or self.last != (result.status, result.message):
            self.checkpoint()
        if not self.closed:
            checking = self.last and self.last[0] == "checking"
            self.report(result.status, result.message)
            if checking:
                self.emit({"type": "status", "phase": "idle"})
            if result.status == "waiting":
                self.timer = asyncio.get_running_loop().call_later(RETRY_SECONDS, self.start)

    async def handle(self, request):
        kind = request.get("type")
        if not self.task:
            if kind == "merge":
                self.idle(manual=True)
                return True
            if self.timer and kind == "cancel_prompt" and not self.session._task:
                self.timer.cancel()
                self.timer = None
                self.saved.data.integration = "blocked"
                self.checkpoint()
                self.report("blocked", "Merge paused. Use /merge to retry.")
                return True
            return False
        if kind in ("approval", "approvals_off"):
            await self.session.handle(request)
        elif kind in ("cancel_prompt", "cancel_verification"):
            if not self.task.cancelling():
                self.task.cancel()
        elif kind == "prepare_workspace_switch":
            self.emit({"type": "workspace_switch_blocked", "message": "Finish or cancel the local merge first."})
        else:
            self.emit({"type": "error", "message": "Merge in progress. Wait or use /cancel, then retry."})
        return True

    async def close(self):
        self.closed = True
        if self.timer:
            self.timer.cancel()
        if self.task:
            if not self.task.cancelling():
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
