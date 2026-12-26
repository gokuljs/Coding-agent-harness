"""Private conversation storage. Listing chats never deserializes a transcript."""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from pathlib import Path

from .workspace_identity import SessionError, identity

_PREVIEW_MESSAGES = 8
_PREVIEW_CHARS = 1024


def directory(workspace=None):
    home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not home.is_absolute():
        raise SessionError("Use an absolute XDG_STATE_HOME directory.")
    root = home / "cipher" / "store"
    if workspace is not None and root.resolve().is_relative_to(Path(workspace).resolve()):
        raise SessionError("Keep Cipher session storage outside the selected workspace.")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SessionError("The Cipher store must be a private directory.")
    return root


def _check_id(session_id):
    if not re.fullmatch(r"[0-9a-f]{32}", session_id):
        raise SessionError("Invalid session ID.")


def _lock(stack, fd, reset):
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if reset else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SessionError("Cipher is resetting or another session is still open.") from None


@contextmanager
def lifecycle(*, reset=False, profile=False, workspace=None):
    # Only stable paths participate. Replacing a locked settings file would
    # silently drop protection for the next writer.
    with ExitStack() as stack:
        flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
        _lock(stack, os.open(directory(), flags), reset)
        if profile:
            from .feedback.permissions import TrustStore
            from .settings import _folder

            # Multiple state roots may share the same settings or trust grants.
            # Never create an account directory just to look up chat history.
            config = _folder(workspace)
            if config.is_dir():
                folder = os.open(config, flags)
                stack.callback(os.close, folder)
                info = os.fstat(folder)
                if info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise SessionError("Keep the Cipher configuration directory private (mode 0700).")
                fd = os.open(".reset.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             0o600, dir_fd=folder)
                _lock(stack, fd, reset)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                    raise SessionError("Cannot lock shared Cipher settings.")
            trust = TrustStore().directory
            if trust.is_dir():
                _lock(stack, os.open(trust, flags), reset)
        yield


@contextmanager
def session_lock(session_id, workspace=None):
    _check_id(session_id)
    with lifecycle(profile=True, workspace=workspace):
        fd = os.open(directory() / (session_id + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SessionError("This session is already open.") from None
            yield
        finally:
            os.close(fd)


@asynccontextmanager
async def publication_lock(project: Path):
    """Serialize the final version check and write, never model or verification work."""
    device, inode = identity(project)
    with lifecycle():
        path = directory(project) / f"publish-{device}-{inode}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(.015)
            if identity(project) != (device, inode):
                raise SessionError("The destination folder changed while waiting to publish.")
            yield
        finally:
            os.close(fd)


@contextmanager
def connect():
    with lifecycle():
        path = directory() / "history.sqlite3"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise SessionError("Keep Cipher history private (mode 0600).")
        finally:
            os.close(fd)
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            version, = db.execute("PRAGMA user_version").fetchone()
            if version in (0, 1, 2):
                # Existing chats gain a preview on their next save. Never read or
                # rewrite their transcripts to upgrade the schema at launch.
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS chats (
                        id TEXT PRIMARY KEY, project TEXT NOT NULL, device TEXT NOT NULL, inode TEXT NOT NULL,
                        workspace TEXT NOT NULL, execution TEXT, provider TEXT, model TEXT,
                        integration TEXT, title TEXT, updated INTEGER NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS recent_chats ON chats(project, updated DESC, id DESC);
                    CREATE TABLE IF NOT EXISTS snapshots (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS previews (id TEXT PRIMARY KEY, messages TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS prompt_receipts (
                        session_id TEXT NOT NULL, request_id TEXT NOT NULL, digest BLOB NOT NULL,
                        PRIMARY KEY (session_id, request_id)
                    );
                    PRAGMA user_version=3;
                    COMMIT;
                """)
            elif version != 3:
                raise SessionError("This history needs a newer version of Cipher.")
            db.row_factory = sqlite3.Row
            yield db


def claim_prompt(session_id: str, request_id: str, text: str) -> bool:
    """Claim a validated prompt once, without storing a second copy of its text."""
    digest = hashlib.sha256(text.encode()).digest()
    key = session_id, request_id
    with connect() as db:
        cursor = db.execute("INSERT OR IGNORE INTO prompt_receipts VALUES (?, ?, ?)", (*key, digest))
        if cursor.rowcount:
            return True
        previous, = db.execute(
            "SELECT digest FROM prompt_receipts WHERE session_id=? AND request_id=?", key
        ).fetchone()
        if previous != digest:
            raise SessionError("This request ID already belongs to another message.")
        return False


def _excerpts(messages):
    """Take the tail of the masked snapshot, using only visible text parts."""
    excerpts = []
    for message in reversed(messages):
        for part in reversed(message.get("parts", ())):
            match message.get("kind"), part.get("part_kind"):
                case "request", "user-prompt":
                    role = "user"
                case "response", "text":
                    role = "assistant"
                case _:
                    continue
            text = part.get("content")
            if not isinstance(text, str) or not text:
                continue
            if len(text) > _PREVIEW_CHARS:
                text = text[:_PREVIEW_CHARS - 1] + "…"
            excerpts.append({"role": role, "text": text})
            if len(excerpts) == _PREVIEW_MESSAGES:
                return excerpts[::-1]
    return excerpts[::-1]


def save(session_id, data):
    _check_id(session_id)
    encoded = json.dumps(data, allow_nan=False, separators=(",", ":"))
    excerpts = json.dumps(_excerpts(data.get("messages", ())), ensure_ascii=False)
    project = data.get("original_workspace") or data["workspace"]
    device, inode = data.get("original_workspace_identity") or data["identity"]
    directory(project)
    with connect() as db:
        db.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?)", (session_id, encoded))
        db.execute("INSERT OR REPLACE INTO chats VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (session_id, project, str(device), str(inode), data["workspace"], data.get("execution"),
                    data.get("provider"), data.get("model"), data.get("integration", "primary"),
                    data.get("title"), time.time_ns()))
        db.execute("INSERT OR REPLACE INTO previews VALUES (?, ?)", (session_id, excerpts))


def preview(workspace: Path, session_id: str) -> list[dict]:
    _check_id(session_id)
    project = workspace.resolve()
    try:
        device, inode = identity(project)
    except (FileNotFoundError, NotADirectoryError):
        return []
    directory(project)
    with connect() as db:
        row = db.execute("""
            SELECT messages FROM previews JOIN chats USING (id)
            WHERE id=? AND project=? AND device=? AND inode=?
        """, (session_id, str(project), str(device), str(inode))).fetchone()
    return json.loads(row[0]) if row else []


def read(session_id):
    _check_id(session_id)
    with connect() as db:
        row = db.execute("SELECT data FROM snapshots WHERE id=?", (session_id,)).fetchone()
    if row is None:
        raise FileNotFoundError(session_id)
    return json.loads(row[0])


def summaries(workspace=None, *, include_titles=False, limit=None, offset=0):
    if include_titles and workspace is None:
        raise SessionError("Choose a workspace to list conversation titles.")
    query = """SELECT id, project AS original_workspace, workspace, execution, provider,
                      model, integration, updated / 1e9 AS updated_at"""
    if include_titles:
        query += ", title"
    query += " FROM chats"
    args = []
    if workspace is not None:
        project = Path(workspace).resolve()
        directory(project)
        query += " WHERE project=?"
        args.append(str(project))
        if include_titles:
            query += " AND device=? AND inode=?"
            args.extend(map(str, identity(project)))
    query += " ORDER BY updated DESC, id DESC LIMIT ? OFFSET ?"
    with connect() as db:
        return [dict(row) for row in db.execute(query, (*args, -1 if limit is None else limit, offset))]


def exists(session_id):
    _check_id(session_id)
    with connect() as db:
        return db.execute("SELECT 1 FROM chats WHERE id=?", (session_id,)).fetchone() is not None
