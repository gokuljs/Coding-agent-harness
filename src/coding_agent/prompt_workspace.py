"""Hold one Local prompt's writes until its combined verification has finished."""

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .feedback.providers.review import ReviewProvider
from .feedback.session import VerificationSession
from .local_actions import LocalActions, _blocking
from .microvm_patch import PatchConflict
from .task_workspace import TaskChanges, TaskWorkspace
from .tools import WorkspaceTools

if TYPE_CHECKING:
    from .agent import AgentSession


def review_reason(files, verdict, *, unattended, removes_directories=False):
    """Both local and guest changes must satisfy the same publication policy."""
    if not verdict:
        return "No verification decision for these files."
    if verdict.action != "pass" and not verdict.no_applicable_check:
        return verdict.detail or "Verification incomplete."
    if removes_directories or any(not c.after or c.after.kind != "file" or
                                  (c.before and c.before.kind != "file") for c in files._changes):
        return "Deletions and link changes need review."
    if verdict.no_applicable_check and not unattended and any(c.before for c in files._changes):
        return verdict.detail
    return ""


@dataclass
class PendingPatch:
    workspace: TaskWorkspace
    changes: TaskChanges
    reason: str

    @property
    def preview(self):
        return f"Unverified changes · {self.reason}\n\n{self.changes.preview}"

    async def apply(self):
        self.changes.apply()

    def close(self):
        self.workspace.close()


class PromptWorkspace:
    """Bind actions, checks and services to the same private source tree."""

    def __init__(self, session: "AgentSession"):
        self.local = session._local
        self.verification = session.verification
        self.providers = session.feedback.providers
        self.work = TaskWorkspace(self.local.tools.root)
        self.retained = False
        self.grants: set[int] = set()

    async def enter(self, session: "AgentSession"):
        if not os.path.samestat(self.local.dependencies.identity, self.work.root.stat()):
            raise PatchConflict("The selected folder was replaced. Start a new session.")
        await _blocking(self.work.prepare, baseline=session.local_snapshot)
        if session.saved_id:
            session.local_snapshot = self.work._before
        local = LocalActions(WorkspaceTools(self.work.path), session._review_changes, private=True)
        session._local = local
        session._services.root = self.work.path
        session._services.dependencies = local.dependencies
        engine = session.feedback
        engine.root = self.work.path
        # Earlier disposable service checks observed host inodes. They cannot
        # be compared with a freshly materialized copy.
        engine._observed = None
        engine.baselines.clear()
        engine.providers = [provider for provider in self.providers
                            if provider is not self.verification.provider and not isinstance(provider, ReviewProvider)]
        session.verification = VerificationSession(engine, session.approve_verification,
                                                   dependencies=local.dependencies)
        session.verification.workspace = self.work.root
        if any(isinstance(provider, ReviewProvider) for provider in self.providers):
            engine.providers.append(ReviewProvider(engine.root))

    async def exit(self, session: "AgentSession"):
        try:
            if session._local is not self.local:
                await session.verification.close()
                await session._local.tools.runtime.close()
                await self.local.end_task()
        finally:
            session.verification = self.verification
            session.feedback.root = self.work.root
            session.feedback.providers = self.providers
            session._local = self.local
            session._services.root = self.work.root
            session._services.dependencies = self.local.dependencies
            if not self.retained:
                self.work.close()

    async def publish(self, session: "AgentSession", reason: str = "", *, verdict=None) -> str:
        patch = await _blocking(self.work.changes)
        if patch.empty:
            return ""
        if not reason and (session.saved_id or session.unattended):
            reason = review_reason(patch._files, verdict, unattended=session.unattended,
                                   removes_directories=bool(patch._removed))
        if session._steering or session._closed:
            reason = reason or "Publication interrupted."
        session.remember_patch(patch._files, reason or "Publication interrupted or declined.", local=patch)
        if reason and session.saved_id:
            return "\nChanges saved for review. Use Ctrl+G to inspect them and /apply to review."
        if reason:
            if session._pending_patch:
                session._pending_patch.close()
            session._pending_patch = PendingPatch(self.work, patch, reason)
            self.retained = True
            return "\nNo checkout changes. Use /apply to review the unverified patch."
        revoked = any(grant != session._approval_revision for grant in self.grants)
        if (revoked or patch.needs_approval) and not await session._review_changes(patch.preview):
            if session._steering:
                return ""
            raise PatchConflict("Publication declined. No changes were applied.")
        # The patch owns the exact bytes that were checked. Do not re-read
        # the private tree after approval or silently rebase onto user edits.
        await session.publish_patch(lambda: _blocking(patch.apply))
        session.result.files_modified = patch.file_count
        session._publication("applied", patch._files._changes, verified=session.result.verification == "pass")
        return ""
