"""Private, local conversation snapshots shared by the CLI and TUI."""

import hashlib
import sqlite3
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart

from .conversation_titles import conversation_title
from .feedback.state import CheckResult, Run
from . import session_store as store
from .session_store import summaries as list_sessions
from .trace_payloads import _mask
from .worktrees import SessionError, Workspace, checkout_root, identity, reserve, validate_workspace


def fingerprint(entry):
    if entry is None:
        return None
    return f"{entry.kind}:{entry.mode}:{hashlib.sha256(entry.data).hexdigest()}"


class Publication(BaseModel):
    before: str | None
    after: str | None
    verified: bool


class Summary(Workspace):
    version: Literal[1] = 1
    execution: Literal["local", "microvm"]
    provider: str
    model: str
    title: str | None = None


class Snapshot(Summary):
    publications: dict[str, Publication] = {}
    endpoint: str | None = None
    messages: list[ModelMessage] = []
    checks: list[tuple[Run, CheckResult]] = []
    revision: int = 0
    spending: dict | None = None

    def refresh_title(self):
        prompts = (
            part.content for message in self.messages if isinstance(message, ModelRequest)
            for part in message.parts if isinstance(part, UserPromptPart)
        )
        self.title = conversation_title(prompts, self.title)

    def transcript(self):
        """Replay only visible conversation text, never tools or approval events."""
        for message in self.messages:
            for part in message.parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                    yield {"type": "message", "role": "user", "text": part.content[:100_000]}
                elif isinstance(part, TextPart):
                    yield {"type": "message", "role": "assistant", "text": part.content[:100_000]}

    def restore(self, session):
        if self.messages:
            session._history = list(self.messages)
            session._private = True
        session.feedback.state.history.extend(self.checks)
        session.feedback.state.revision = self.revision
        if self.spending is not None:
            try:
                session._supervisor.spending.restore(self.spending)
            except (KeyError, ValueError, AttributeError, TypeError):
                raise SessionError("Invalid session spending records.") from None

    def capture(self, session):
        history = session._history
        # A shutdown during tool execution can leave an unmatched tool call.
        if history and isinstance(history[-1], ModelResponse) and any(isinstance(p, ToolCallPart) for p in history[-1].parts):
            history = history[:-1]
        self.messages = list(history)
        self.checks = list(session.feedback.state.history)
        self.revision = session.feedback.state.revision
        self.spending = session._supervisor.spending.checkpoint()


def project_workspace(workspace: Path) -> Path:
    """Only a private saved registration may link a child to its original project."""
    root = Path(workspace).resolve()
    tree = checkout_root(root)
    match = re.fullmatch(r"worktree-([0-9a-f]{32})", tree.name)
    if match and tree.parent == store.directory().resolve():
        try:
            data = Summary.model_validate(store.read(match[1]))
        except FileNotFoundError:
            return root
        validate_workspace(data)
        if data.workspace == root and data.original_workspace and data.checkout == tree:
            return data.original_workspace
    return root


def read_snapshot(session_id):
    try:
        data = Snapshot.model_validate(store.read(session_id))
        validate_workspace(data)
        if store.directory().resolve().is_relative_to(data.workspace):
            raise SessionError("Keep Cipher session storage outside the selected workspace.")
        if not data.messages or not isinstance(data.messages[0], ModelRequest):
            raise SessionError("The saved conversation is incomplete.")
        data.refresh_title()
        return data
    except FileNotFoundError:
        raise SessionError("Session not found. Old JSON chats are excluded from SQLite history.") from None
    except SessionError:
        raise
    except (ValueError, OSError, sqlite3.Error):
        raise SessionError("Could not read the saved session.") from None


class SessionFile:
    def __init__(self, session_id, data, activity=None):
        self.id = session_id
        self.data = data
        self._activity = activity

    def set_busy(self, busy: bool):
        if self._activity is None:
            return
        if busy:
            if not self._activity.acquire():
                raise SessionError("The checkout is being updated. Retry after the merge finishes.")
        else:
            self._activity.release()

    def record_publication(self, changes, verified: bool):
        """Remember both sides of each published edit. Never absorb a user's intervening edits."""
        for change in changes:
            old = self.data.publications.get(change.path)
            before = fingerprint(change.before)
            after = fingerprint(change.after)
            if old:
                verified_for_path = verified and old.verified and old.after == before
                before = old.before
            else:
                verified_for_path = verified
            if before == after:
                self.data.publications.pop(change.path, None)
            else:
                self.data.publications[change.path] = Publication(before=before, after=after, verified=verified_for_path)
            if self.data.checkout != self.data.original_checkout:
                self.data.integration = "pending"

    def save(self, session):
        self.data.capture(session)
        self.checkpoint()

    def ensure_started(self, session):
        """Give first-turn proposals a resumable owner before any file write."""
        if self.data.messages:
            return
        # Only the initial request is safe to replay at this point. A model
        # response may contain unfinished tool calls or claim premature success.
        prompt = next((message for message in session._history if isinstance(message, ModelRequest)
                       and any(isinstance(part, UserPromptPart) for part in message.parts)), None)
        if prompt is None:
            raise SessionError("Cannot save changes without the original request.")
        data = self.data.model_copy(update={"messages": [prompt],
                                            "spending": session._supervisor.spending.checkpoint()})
        SessionFile(self.id, data).checkpoint()

    def checkpoint(self):
        if not self.data.messages:
            return
        self.data.refresh_title()
        payload = self.data.model_dump(mode="json")
        # Keep credentials and permissions out of resumable conversation history.
        payload["messages"] = _mask(payload["messages"])
        payload["checks"] = _mask(payload["checks"])
        Snapshot.model_validate(payload)
        try:
            store.save(self.id, payload)
        except sqlite3.Error as error:
            raise SessionError("Could not save this conversation.") from error


@contextmanager
def open_session(settings, *, resume=None, workspace=None, execution=None, provider=None, model=None,
                 isolated=False, parallel=False):
    """Lock through final save so two processes cannot fork one budget or history."""
    session_id = uuid4().hex if resume is None else resume
    root = Path(workspace or ".").resolve()
    store.directory(root)
    with store.session_lock(session_id, root):
        if resume is not None:
            data = read_snapshot(session_id)
            if workspace is not None and Path(workspace).resolve() != data.workspace:
                raise SessionError("Resume in the original workspace or start a new session.")
        else:
            if not root.is_dir():
                raise SessionError("Choose an existing workspace directory.")
            data = Snapshot(workspace=root, identity=identity(root), execution="local",
                            provider=settings.get("CODING_AGENT_PROVIDER", "").strip().lower(),
                            model=settings.get("CODING_AGENT_MODEL", "").strip())
            execution = execution or settings.get("CIPHER_EXECUTION", "local")
        if execution is not None:
            if execution not in ("local", "microvm"):
                raise SessionError("Choose local or microvm for execution.")
            data.execution = execution
        if provider is not None:
            selected = provider.strip().lower()
            if selected != data.provider and not (model or "").strip():
                raise SessionError("Specify --model when changing providers.")
            data.provider = selected
        if model is not None:
            data.model = model.strip()
        endpoint = settings.get("CODING_AGENT_BASE_URL", "").strip() if data.provider == "self-hosted" else None
        if data.endpoint and endpoint != data.endpoint and provider is None:
            raise SessionError("The self-hosted endpoint changed. Specify --provider explicitly to switch.")
        data.endpoint = endpoint
        settings["CODING_AGENT_PROVIDER"] = data.provider
        settings["CODING_AGENT_MODEL"] = data.model
        # The interactive worker and unattended runner stage edits privately.
        # Only old linked sessions still need the checkout integration protocol.
        if isolated and (data.checkout is None or data.checkout == data.original_checkout):
            validate_workspace(data)
            yield SessionFile(session_id, data)
            return
        with reserve(data, session_id, parallel=parallel and resume is None) as activity:
            yield SessionFile(session_id, data, activity)
