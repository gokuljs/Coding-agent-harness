"""Private, local conversation snapshots shared by the CLI and TUI."""

import fcntl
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

from .feedback.state import CheckResult, Run
from .trace_payloads import _mask


class SessionError(ValueError):
    """A saved session cannot be opened safely."""


class Snapshot(BaseModel):
    version: Literal[1] = 1
    workspace: Path
    identity: tuple[int, int]
    execution: Literal["local", "microvm"]
    provider: str
    model: str
    endpoint: str | None = None
    messages: list[ModelMessage] = []
    checks: list[tuple[Run, CheckResult]] = []
    revision: int = 0
    spending: dict | None = None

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
        # A budget stop during tool execution can leave an unmatched tool call.
        if isinstance(history[-1], ModelResponse) and any(isinstance(p, ToolCallPart) for p in history[-1].parts):
            history = history[:-1]
        self.messages = list(history)
        self.checks = list(session.feedback.state.history)
        self.revision = session.feedback.state.revision
        self.spending = session._supervisor.spending.checkpoint()


def _identity(root):
    info = root.stat()
    return info.st_dev, info.st_ino


def _path(session_id, workspace=None):
    if not re.fullmatch(r"[0-9a-f]{32}", session_id):
        raise SessionError("Invalid session ID.")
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
    return folder / f"{session_id}.json"


def read_snapshot(session_id):
    path = _path(session_id)
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise SessionError("The saved session must be a private file.")
            data = Snapshot.model_validate_json(stream.read())
        if (not data.workspace.is_absolute() or not data.workspace.is_dir()
                or data.workspace.resolve() != data.workspace or _identity(data.workspace) != data.identity):
            raise SessionError("The saved workspace is unavailable.")
        if path.resolve().is_relative_to(data.workspace):
            raise SessionError("Keep Cipher session storage outside the selected workspace.")
        if not data.messages or not isinstance(data.messages[0], ModelRequest):
            raise SessionError("The saved conversation is incomplete.")
        return data
    except FileNotFoundError:
        raise SessionError("Session not found.") from None
    except SessionError:
        raise
    except (ValueError, OSError):
        raise SessionError("Could not read the saved session.") from None


class SessionFile:
    def __init__(self, session_id, path, data):
        self.id = session_id
        self.path = path
        self.data = data

    def save(self, session):
        self.data.capture(session)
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
def open_session(settings, *, resume=None, workspace=None, execution=None, provider=None, model=None):
    """Lock through final save so two processes cannot fork one budget or history."""
    session_id = uuid4().hex if resume is None else resume
    root = Path(workspace or ".").resolve()
    path = _path(session_id, root if resume is None else None)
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
            data = Snapshot(workspace=root, identity=_identity(root), execution="local",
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
        yield SessionFile(session_id, path, data)
    finally:
        os.close(lock)
