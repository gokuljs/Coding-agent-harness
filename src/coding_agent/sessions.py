"""Private, local conversation snapshots shared by the CLI and TUI."""

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart

from .context.compaction import SUMMARY_HEADER
from .feedback.state import CheckResult, Run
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


def _short_title(text: str) -> str:
    return " ".join(_mask(text).split())[:70]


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
        """Keep the first request through compaction. A cleared history loses its title."""
        for message in self.messages:
            if not isinstance(message, ModelRequest):
                continue
            for part in message.parts:
                if not isinstance(part, UserPromptPart) or not isinstance(part.content, str):
                    continue
                if part.content.startswith(SUMMARY_HEADER) or not part.content.strip():
                    continue
                self.title = _short_title(self.title or part.content)
                return
        self.title = ""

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


def _folder(workspace=None):
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    if not state.is_absolute():
        raise SessionError("Use an absolute XDG_STATE_HOME directory.")
    folder = state / "cipher" / "sessions"
    if workspace is not None and folder.resolve().is_relative_to(workspace):
        raise SessionError("Keep Cipher session storage outside the selected workspace.")
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SessionError("The Cipher sessions directory must be private.")
    return folder


def _path(session_id, workspace=None):
    if not re.fullmatch(r"[0-9a-f]{32}", session_id):
        raise SessionError("Invalid session ID.")
    return _folder(workspace) / f"{session_id}.json"


def _read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SessionError("The saved session must be a private file.")
        return stream.read(), info.st_mtime


def _sidebar_title(data: Summary, raw: bytes) -> str:
    if data.title is not None:
        return _short_title(data.title)
    # Derive titles for older snapshots without locking a checkout or changing its timestamp.
    try:
        legacy = Snapshot.model_validate_json(raw)
    except ValueError:
        return ""
    legacy.refresh_title()
    return legacy.title or ""


def list_sessions(workspace: Path | None = None, *, include_titles: bool = False) -> list[dict]:
    """List metadata. Only the local sidebar for a matching workspace requests private titles."""
    selected = Path(workspace).resolve() if workspace is not None else None
    if include_titles and selected is None:
        raise SessionError("Choose a workspace to list conversation titles.")
    selected_identity = identity(selected) if include_titles else None
    rows = []
    for path in _folder(selected).glob("*.json"):
        if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
            continue
        try:
            raw, updated = _read(path)
            data = Summary.model_validate_json(raw)
        except (OSError, ValueError):
            continue
        original = data.original_workspace or data.workspace
        if selected is not None and selected not in (data.workspace, original):
            continue
        row = dict(id=path.stem, workspace=str(data.workspace), original_workspace=str(original),
                   execution=data.execution, provider=data.provider, model=data.model,
                   integration=data.integration, updated_at=updated)
        expected = data.identity if selected == data.workspace else data.original_workspace_identity
        if include_titles and selected_identity == expected:
            row["title"] = _sidebar_title(data, raw)
        rows.append(row)
    return sorted(rows, key=lambda row: row["updated_at"], reverse=True)


def project_workspace(workspace: Path) -> Path:
    """Only a private saved registration may link a child to its original project."""
    root = Path(workspace).resolve()
    tree = checkout_root(root)
    match = re.fullmatch(r"worktree-([0-9a-f]{32})", tree.name)
    if match and tree.parent == _folder().resolve():
        try:
            raw, _ = _read(_path(match[1]))
            data = Summary.model_validate_json(raw)
        except FileNotFoundError:
            return root
        validate_workspace(data)
        if data.workspace == root and data.original_workspace and data.checkout == tree:
            return data.original_workspace
    return root


def read_snapshot(session_id):
    path = _path(session_id)
    try:
        raw, _ = _read(path)
        data = Snapshot.model_validate_json(raw)
        validate_workspace(data)
        if path.resolve().is_relative_to(data.workspace):
            raise SessionError("Keep Cipher session storage outside the selected workspace.")
        if not data.messages or not isinstance(data.messages[0], ModelRequest):
            raise SessionError("The saved conversation is incomplete.")
        data.refresh_title()
        return data
    except FileNotFoundError:
        raise SessionError("Session not found.") from None
    except SessionError:
        raise
    except (ValueError, OSError):
        raise SessionError("Could not read the saved session.") from None


class SessionFile:
    def __init__(self, session_id, path, data, activity=None):
        self.id = session_id
        self.path = path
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

    def checkpoint(self):
        if not self.data.messages:
            return
        self.data.refresh_title()
        payload = self.data.model_dump(mode="json")
        # Keep credentials and permissions out of resumable conversation history.
        payload["messages"] = _mask(payload["messages"])
        payload["checks"] = _mask(payload["checks"])
        encoded = json.dumps(payload, allow_nan=False)
        Snapshot.model_validate_json(encoded)
        with NamedTemporaryFile(dir=self.path.parent, mode="w", delete=False) as stream:
            try:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(stream.name, self.path)
            finally:
                Path(stream.name).unlink(missing_ok=True)


@contextmanager
def open_session(settings, *, resume=None, workspace=None, execution=None, provider=None, model=None, parallel=False):
    """Lock through final save so two processes cannot fork one budget or history."""
    session_id = uuid4().hex if resume is None else resume
    root = Path(workspace or ".").resolve()
    path = _path(session_id, checkout_root(root) if resume is None else None)
    if resume is not None and not path.is_file():
        raise SessionError("Session not found.")
    lock = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SessionError("This session is already open.") from None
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
        with reserve(data, path, parallel=parallel and resume is None) as activity:
            yield SessionFile(session_id, path, data, activity)
    finally:
        os.close(lock)
