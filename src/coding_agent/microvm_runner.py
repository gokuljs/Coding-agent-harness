"""Authenticated, in-memory tool runner for one Cipher MicroVM."""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import difflib
import hashlib
import hmac
import json
import os
import posixpath
import pwd
import re
import shutil
import stat
import tempfile
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from time import monotonic_ns
from typing import Any

from coding_agent.feedback.execution.guest import GuestSession
from coding_agent.microvm_image import health
from coding_agent.microvm_patch import _diff_entries, merge_entries
from coding_agent.microvm_policy import ISOLATION_REQUIRED, PROCESS_TOOLS, READ_TOOLS, loopback, routine
from coding_agent.microvm_registry import PUBLIC
from coding_agent.microvm_workspace import FileEntry, WorkspaceError, decode_manifest, exportable, read_entry
from coding_agent.feedback.providers.browser import BrowserResult
from coding_agent.feedback.providers.runtime import RUNTIME_TOOLS, RuntimeTools
from coding_agent.tools import MAX_PREVIEW_BYTES, PreparedTool, WorkspaceToolError, WorkspaceTools
from coding_agent.tools import _ProcessOutput, _capture, _kill_group

MAX_REQUEST_BYTES = 80 * 1024 * 1024
MAX_WORKSPACE_BYTES = 48 * 1024 * 1024
MAX_FILES = 50_000
MAX_CALLS = 512
MAX_CHANGES = 512
CALL_ID = re.compile(r"[a-zA-Z0-9_.:-]{1,128}\Z")
WORKSPACE_ID = re.compile(r"[0-9a-f]{32}\Z")
GENERATED_NAMES = {
    "node_modules", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache",
    "target", "test-results", "playwright-report",
}
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class RequestError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class WorkspaceFile:
    path: str
    kind: str
    mode: int
    data: bytes

    def json(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "mode": self.mode,
            "data": base64.b64encode(self.data).decode("ascii"),
        }


def _safe_path(value: Any) -> PurePosixPath:
    if not isinstance(value, str) or "\0" in value or len(value) > 4096:
        raise RequestError(400, "Invalid workspace path.")
    path = PurePosixPath(value)
    if (
        not path.parts or path.is_absolute() or str(path) != value or ".." in path.parts
        or not exportable(path.parts)
    ):
        raise RequestError(400, "A safe relative workspace path is required.")
    return path


def _safe_link(path: PurePosixPath, data: bytes) -> str:
    try:
        target = data.decode("utf-8")
    except UnicodeDecodeError:
        raise RequestError(400, "Workspace symlinks must have a UTF-8 target.") from None
    resolved = posixpath.normpath(posixpath.join(str(path.parent), target))
    if not target or "\0" in target or target.startswith("/") or resolved == ".." or resolved.startswith("../"):
        raise RequestError(400, "Workspace symlinks must stay inside the workspace.")
    if resolved != ".":
        _safe_path(resolved)
    return target


def _upload_files(raw: Any) -> list[WorkspaceFile]:
    if not isinstance(raw, list):
        raise RequestError(400, "Workspace files must be a list.")
    if len(raw) > MAX_FILES:
        raise RequestError(413, "The workspace contains too many files.")
    files = {}
    size = 0
    for value in raw:
        if not isinstance(value, dict):
            raise RequestError(400, "Invalid workspace file.")
        path = _safe_path(value.get("path"))
        kind, mode, data = value.get("kind"), value.get("mode"), value.get("data")
        allowed_modes = (0o644, 0o755) if kind == "file" else (0o777,)
        if kind not in ("file", "symlink") or type(mode) is not int or mode not in allowed_modes or not isinstance(data, str):
            raise RequestError(400, "Invalid workspace file metadata.")
        try:
            decoded = base64.b64decode(data, validate=True)
        except (ValueError, binascii.Error):
            raise RequestError(400, "Invalid workspace file content.") from None
        size += len(decoded)
        if size > MAX_WORKSPACE_BYTES:
            raise RequestError(413, "The workspace exceeds the 48 MiB data limit.")
        if path in files:
            raise RequestError(400, "Duplicate workspace path.")
        if kind == "symlink":
            _safe_link(path, decoded)
        files[path] = WorkspaceFile(str(path), kind, mode, decoded)
    if any(parent in files for path in files for parent in path.parents):
        raise RequestError(400, "A workspace file cannot be an ancestor of another path.")
    return list(files.values())


def _seed_workspace(root: Path, files: list[WorkspaceFile], owner: tuple[int, int] | None) -> None:
    if root.exists() and (not root.is_dir() or root.is_symlink() or any(root.iterdir())):
        raise RequestError(409, "The workspace must be empty before initialization.")
    staging = Path(tempfile.mkdtemp(prefix=".cipher-workspace-", dir=root.parent))
    try:
        for file in files:
            path = staging / file.path
            path.parent.mkdir(parents=True, exist_ok=True)
            if file.kind == "file":
                with path.open("xb") as writer:
                    writer.write(file.data)
                path.chmod(file.mode)
            else:
                path.symlink_to(_safe_link(PurePosixPath(file.path), file.data))
        for file in files:
            if file.kind != "symlink":
                continue
            try:
                resolved = (staging / file.path).resolve()
            except RuntimeError:
                raise RequestError(400, "Workspace symlinks cannot form a cycle.") from None
            if not resolved.is_relative_to(staging):
                raise RequestError(400, "Workspace symlinks must stay inside the workspace.")
        if owner:
            for path in staging.rglob("*"):
                os.chown(path, *owner, follow_symlinks=False)
            os.chown(staging, *owner)
        staging.rename(root)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def _snapshot(root: Path, included: set[str]) -> dict[str, WorkspaceFile]:
    files: dict[str, WorkspaceFile] = {}
    size = 0

    def visit(fd: int, parent: PurePosixPath, generated: bool) -> None:
        nonlocal size
        with os.scandir(fd) as entries:
            for entry in entries:
                path = parent / entry.name
                if not exportable(path.parts):
                    continue
                name = str(path)
                hidden = generated or entry.name in GENERATED_NAMES
                if hidden and name not in included:
                    continue
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=fd)
                    try:
                        visit(child, path, hidden)
                    finally:
                        os.close(child)
                    continue
                if stat.S_ISLNK(info.st_mode):
                    data = os.readlink(entry.name, dir_fd=fd).encode("utf-8")
                    _safe_link(path, data)
                    file = WorkspaceFile(name, "symlink", 0o777, data)
                elif stat.S_ISREG(info.st_mode):
                    child = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                    with os.fdopen(child, "rb") as stream:
                        actual = os.fstat(stream.fileno())
                        if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1:
                            raise RequestError(409, "A workspace file changed during the snapshot.")
                        data = stream.read(MAX_WORKSPACE_BYTES - size + 1)
                    mode = 0o755 if actual.st_mode & 0o111 else 0o644
                    file = WorkspaceFile(name, "file", mode, data)
                else:
                    continue
                files[name] = file
                size += len(file.data)
                if size > MAX_WORKSPACE_BYTES or len(files) > MAX_FILES:
                    raise RequestError(413, "The workspace exceeds the snapshot limits.")

    descriptor = os.open(root, DIRECTORY_FLAGS)
    try:
        visit(descriptor, PurePosixPath("."), False)
    finally:
        os.close(descriptor)
    return files


def _changes(before: dict[str, WorkspaceFile], after: dict[str, WorkspaceFile]) -> list[dict[str, str]]:
    result = []
    remaining = MAX_PREVIEW_BYTES
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        if len(result) >= MAX_CHANGES:
            break
        change = {"path": path, "status": "added" if old is None else "deleted" if new is None else "modified"}
        result.append(change)
        if not remaining or (old and old.kind != "file") or (new and new.kind != "file"):
            continue
        a = old.data if old else b""
        b = new.data if new else b""
        if b"\0" in a or b"\0" in b or len(a) + len(b) > MAX_PREVIEW_BYTES:
            continue
        try:
            lines = difflib.unified_diff(
                a.decode("utf-8").splitlines(keepends=True),
                b.decode("utf-8").splitlines(keepends=True),
                fromfile=f"a/{path}" if old else "/dev/null",
                tofile=f"b/{path}" if new else "/dev/null",
            )
            raw = "".join(lines).encode("utf-8")
        except UnicodeDecodeError:
            continue
        if raw:
            change["diff"] = raw[:remaining].decode("utf-8", "ignore")
            if len(raw) > remaining:
                change["diff"] += "\n[Diff truncated]"
            remaining = max(0, remaining - len(raw))
    return result


@dataclass
class Call:
    name: str
    arguments: dict[str, Any]
    prepared: PreparedTool
    status: dict[str, Any] = field(default_factory=lambda: {"state": "pending", "started": False})
    cancelled: bool = False
    loop: asyncio.AbstractEventLoop | None = None
    task: asyncio.Task | None = None
    finished: threading.Event = field(default_factory=threading.Event)


class Runner:
    def __init__(self, root: Path, account: pwd.struct_passwd | None):
        self.root = root
        self.account = account
        self.owner = (account.pw_uid, account.pw_gid) if account else None
        self.lock = threading.RLock()
        self.token: str | None = None
        self.tools: WorkspaceTools | None = None
        self.included: set[str] = set()
        self.calls: dict[str, Call] = {}
        self.active: Call | None = None
        self.session: GuestSession | None = None
        self.registries = {}
        self.readonly = False
        self.children: dict[str, Runner] = {}
        self.base: dict[str, FileEntry] | None = None
        self.fork_base: dict[str, FileEntry] | None = None
        self.closed = False

    def _authorize(self, token: str) -> None:
        if self.token is None or not hmac.compare_digest(token, self.token):
            raise RequestError(401, "Runner authentication is required.")
        if self.closed:
            raise RequestError(409, "The guest workspace is closed.")

    def initialize(self, token: str, body: dict[str, Any]) -> dict[str, bool | str]:
        with self.lock:
            if self.token is None:
                registries = body.get("registries", PUBLIC)
                if not isinstance(registries, dict) or any(
                    not isinstance(host, str) or kind not in PUBLIC.values() for host, kind in registries.items()
                ):
                    raise RequestError(400, "Invalid guest registry settings.")
                files = _upload_files(body.get("files"))
                _seed_workspace(self.root, files, self.owner)
                self.included = {str(part) for file in files for part in _path_chain(file.path)}
                self.registries = registries
                self.session = GuestSession(self.root, self.account, registries)
                self.tools = WorkspaceTools(
                    self.root, process_runner=self._guest_process, file_owner=self.owner,
                    runtime=RuntimeTools(self.session.runtime_manager, guest=True),
                )
                self.token = token
            else:
                self._authorize(token)
            result = {"ready": True, "isolation_verified": self.session.isolated}
            if self.session.guard and self.session.guard.failure_stage:
                result["isolation_failure"] = self.session.guard.failure_stage
            return result

    def child(self, token: str, identifier: str) -> Runner:
        self._authorize(token)
        child = self.children.get(identifier)
        if child is None:
            raise RequestError(404, "Unknown guest workspace.")
        return child

    def fork(self, token: str, identifier: str, readonly: bool) -> dict[str, Any]:
        """Give a task its own files, scratch home, network, calls and process manager."""
        with self.lock:
            self._authorize(token)
            if not WORKSPACE_ID.fullmatch(identifier) or not isinstance(readonly, bool):
                raise RequestError(400, "Invalid workspace request.")
            if self.readonly and not readonly:
                raise RequestError(403, "This workspace only permits inspection.")
            if identifier in self.children:
                raise RequestError(409, "That workspace already exists.")
            files = self.workspace(token)["files"]
            base = decode_manifest(files)
            directory = self.root.parent / f"cipher-agent-{identifier}"
            directory.mkdir(mode=0o711)
            child = Runner(directory / "project", self.account)
            try:
                if self.account:
                    home = directory / "home"
                    home.mkdir(mode=0o700)
                    os.chown(home, *self.owner)
                    child.account = pwd.struct_passwd((*self.account[:5], str(home), self.account.pw_shell))
                child.readonly = readonly
                child.fork_base = child.base = base
                info = child.initialize(token, {"files": files, "registries": self.registries})
                if self.account and (not self.session.isolated or not child.session.isolated):
                    raise RequestError(409, ISOLATION_REQUIRED)
            except BaseException:
                child.close()
                shutil.rmtree(directory)
                raise
            self.children[identifier] = child
            return {"workspace_id": identifier, **info}

    def _publish(self, current, combined):
        if len(combined) > MAX_FILES or sum(len(item.data) for item in combined.values()) > MAX_WORKSPACE_BYTES:
            raise RequestError(413, "The combined workspace exceeds its limits.")
        patch = _diff_entries(current, combined, context=3)
        patch.apply(self.root, owner=self.owner)
        return {"changes": [change.path for change in patch._changes]}

    def import_workspace(self, token: str, identifier: str, source: str) -> dict[str, list[str]]:
        """Seed a fresh sibling with a prerequisite and its transitive inputs."""
        with self.lock:
            child = self.child(token, identifier)
            sibling = self.child(token, source)
            with child.lock, sibling.lock:
                if (child is sibling or child.calls or child.children or child.base is None
                        or sibling.base is None or sibling.children or child.session.children):
                    raise RequestError(409, "Expected a fresh workspace and a completed prerequisite.")
                current = decode_manifest(child.workspace(token)["files"])
                if current != child.base:
                    raise RequestError(409, "A prerequisite cannot overwrite work already started.")
                incoming = decode_manifest(sibling.workspace(token)["files"])
                inherited = merge_entries(sibling.fork_base, current, sibling.base)
                combined = merge_entries(sibling.base, inherited, incoming)
                result = child._publish(current, combined)
                child.base = combined
                return result

    def merge(self, token: str, identifier: str) -> dict[str, list[str]]:
        with self.lock:
            child = self.child(token, identifier)
            with child.lock:
                if child.base is None or child.children:
                    raise RequestError(409, "The child already merged or still has unfinished work.")
                incoming = decode_manifest(child.workspace(token)["files"])
                if (self.readonly or child.readonly) and incoming != child.base:
                    raise RequestError(403, "A read-only workspace cannot publish changes.")
                current = decode_manifest(self.workspace(token)["files"])
                combined = merge_entries(child.base, current, incoming)
                result = self._publish(current, combined)
                child.base = None
                return result

    def discard(self, token: str, identifier: str) -> dict[str, bool]:
        with self.lock:
            self._authorize(token)
            child = self.children.pop(identifier, None)
        if child:
            child.close()
            shutil.rmtree(child.root.parent)
        return {"discarded": True}

    def close(self):
        if not self.session or self.closed:
            return
        with self.lock:
            for identifier, call in self.calls.items():
                if call.status["state"] in ("pending", "running"):
                    self.cancel(self.token, identifier)
            active = self.active
            self.closed = True
        if active and not active.finished.wait(4):
            raise RequestError(409, "The active guest command did not stop.")
        for child in self.children.values():
            child.close()
            shutil.rmtree(child.root.parent)
        self.children.clear()
        if self.tools:
            self.session.run(self.tools.runtime.close())
        self.session.close()

    def _check_isolation(self):
        if self.account is not None and not self.session.isolated:
            raise RequestError(409, ISOLATION_REQUIRED)

    def process(self, token: str, body: dict[str, Any]):
        self._authorize(token)
        if self.readonly:
            raise RequestError(403, "This workspace only permits inspection.")
        self._check_isolation()
        assert self.session is not None
        try:
            return self.session.run(self.session.process(body))
        except ValueError as error:
            raise RequestError(400, str(error)) from None
        except OSError:
            raise RequestError(409, "Guest process unavailable.") from None

    def workspace(self, token: str) -> dict[str, list[dict[str, Any]]]:
        with self.lock:
            self._authorize(token)
            if self.active is not None:
                raise RequestError(409, "Wait for the active tool call before reading the workspace.")
            files = _snapshot(self.root, self.included)
            return {"files": [file.json() for _, file in sorted(files.items())]}

    def end_task(self, token, body):
        with self.lock:
            self._authorize(token)
            keep = body.get("keep")
            if not isinstance(keep, list) or not all(isinstance(name, str) for name in keep):
                raise RequestError(400, "Expected a list of service names.")
            active = self.active
            children = list(self.children)
            for identifier, call in self.calls.items():
                if call.status["state"] in {"pending", "running"}:
                    self.cancel(token, identifier)
        if active and not active.finished.wait(4):
            raise RequestError(409, "The active guest command did not stop.")
        for identifier in children:
            self.discard(token, identifier)
        self.session.run(self.session.end_task(self.tools.runtime, set(keep)))
        self.tools.clear_logs()
        return {"ended": True}

    def _delete(self, arguments):
        if set(arguments) != {"path"}:
            raise RequestError(400, "Specify exactly one workspace path to delete.")
        path = _safe_path(arguments["path"])

        def version(parent):
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            # Two writes can share a timestamp on the guest filesystem.
            digest = None
            if not stat.S_ISDIR(info.st_mode):
                entry = read_entry(parent, path.name)
                if not entry:
                    raise WorkspaceToolError("The requested entry changed. Review it again.")
                digest = hashlib.sha256(entry.data).digest()
            return info.st_dev, info.st_ino, info.st_ctime_ns, digest, info.st_mode

        with self.tools._directory(path.parent) as parent:
            expected = version(parent)
        directory = stat.S_ISDIR(expected[-1])

        async def delete():
            with self.tools._directory(path.parent) as parent:
                if version(parent) != expected:
                    raise WorkspaceToolError("The requested entry changed. Review it again.")
                remove = os.rmdir if directory else os.unlink
                remove(path.name, dir_fd=parent)
            return f"Deleted {path} in the MicroVM."

        return PreparedTool(f"Delete guest {'empty directory' if directory else 'file'} {path}?", delete)

    def prepare(self, token: str, identifier: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self._authorize(token)
            name, arguments = body.get("name"), body.get("arguments")
            if not isinstance(name, str) or not isinstance(arguments, dict):
                raise RequestError(400, "A tool name and argument object are required.")
            if self.readonly and name not in READ_TOOLS:
                raise RequestError(403, "This workspace only permits inspection.")
            call = self.calls.get(identifier)
            if call is None:
                if self.active is not None:
                    raise RequestError(409, "Another tool call is active.")
                if len(self.calls) >= MAX_CALLS:
                    raise RequestError(409, "The call limit has been reached. Start a new session.")
                assert self.tools is not None
                if name in PROCESS_TOOLS:
                    self._check_isolation()
                if name in {"read", "write", "edit"}:
                    _safe_path(arguments.get("path"))
                if name == "delete":
                    prepared = self._delete(arguments)
                else:
                    prepared = asyncio.run(self.tools.prepare(name, arguments))
                if name == "browser" and not loopback(arguments):
                    raise RequestError(400, "Guest browsing is loopback-only. Use verify_http for an internet request.")
                call = Call(name, arguments, prepared)
                self.calls[identifier] = call
            elif call.name != name or call.arguments != arguments:
                raise RequestError(409, "That call ID belongs to a different request.")
            approval = call.prepared.approval
            if name == "bash" and approval is not None:
                approval = "Sandbox Bash" + approval.removeprefix("Host Bash")
            return {"approval": approval, "auto_eligible": self.session.isolated and routine(name, arguments)}

    def _call(self, token: str, identifier: str) -> Call:
        self._authorize(token)
        call = self.calls.get(identifier)
        if call is None:
            raise RequestError(404, "Unknown tool call.")
        return call

    def status(self, token: str, identifier: str) -> dict[str, Any]:
        with self.lock:
            return dict(self._call(token, identifier).status)

    def execute(self, token: str, identifier: str) -> dict[str, Any]:
        with self.lock:
            call = self._call(token, identifier)
            if call.status["state"] == "pending":
                if self.active is not None:
                    raise RequestError(409, "Another tool call is active.")
                self.active = call
                call.status["state"] = "running"
                threading.Thread(target=self._execute, args=(call,), daemon=True).start()
            return dict(call.status)

    def cancel(self, token: str, identifier: str) -> dict[str, Any]:
        with self.lock:
            call = self._call(token, identifier)
            if call.status["state"] == "pending":
                call.status.update(state="failed", error="The tool call was cancelled before it started.")
            elif call.status["state"] == "running" and not call.cancelled:
                call.cancelled = True
                if call.loop is not None and call.task is not None:
                    call.loop.call_soon_threadsafe(call.task.cancel)
            return dict(call.status)

    def _execute(self, call: Call) -> None:
        started_at = monotonic_ns()
        mutates = call.name in {"bash", "edit", "write", "delete"} or call.name in RUNTIME_TOOLS
        before = None
        outcome: dict[str, Any]
        try:
            if mutates:
                before = _snapshot(self.root, self.included)
            if call.name == "verify_http" and not loopback(call.arguments):
                # A reviewed HTTP request runs on this trusted thread, never by
                # granting the process or its descendants broader network access.
                result = asyncio.run(self._invoke(call))
            else:
                result = self.session.run(self._invoke(call))
            outcome = {"state": "completed", "result": result}
            if isinstance(result, BrowserResult) and call.arguments.get("share_screenshot") is True:
                outcome["screenshot"] = base64.b64encode(result.png).decode()
        except asyncio.CancelledError:
            outcome = {"state": "failed", "error": "The tool call was cancelled."}
        except (WorkspaceToolError, RequestError) as error:
            outcome = {"state": "failed", "error": str(error)}
        except Exception:
            outcome = {"state": "failed", "error": "The runner could not execute the tool call."}
        if before is not None:
            try:
                outcome["changes"] = _changes(before, _snapshot(self.root, self.included))
            except (OSError, ValueError):
                outcome["changes_error"] = "The runner could not capture workspace changes."
        with self.lock:
            outcome['duration_ms'] = (monotonic_ns() - started_at) // 1_000_000
            call.status.update(outcome)
            self.active = None
            call.finished.set()

    async def _invoke(self, call: Call) -> str:
        with self.lock:
            if call.cancelled:
                raise asyncio.CancelledError
            call.loop = asyncio.get_running_loop()
            call.task = asyncio.current_task()
            if call.name != "bash":
                call.status["started"] = True
        try:
            return await call.prepared.execute()
        finally:
            with self.lock:
                call.loop = None
                call.task = None

    async def _guest_process(
        self, argv: list[str], cwd: Path, timeout: int, *, stop_on_limit: bool = False,
    ) -> _ProcessOutput:
        if self.session.guard:
            argv, cwd, options = self.session.guard.launch(argv, cwd)
        else:
            options = {"env": {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}}
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *argv, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, **options,
        ))
        try:
            process = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            if not spawn.cancelled():
                with suppress(OSError):
                    process = await spawn
                    _kill_group(process.pid)
                    with suppress(TimeoutError):
                        await asyncio.wait_for(process.communicate(), 1)
            raise
        with self.lock:
            call = self.active
            if call is not None and call.name == "bash":
                call.status["started"] = True

        assert process.stdout is not None and process.stderr is not None
        output, errors, log = bytearray(), bytearray(), bytearray()
        truncated = False

        async def read(stream: asyncio.StreamReader, buffer: bytearray) -> None:
            nonlocal truncated
            while chunk := await stream.read(8192):
                if _capture(buffer, chunk, prefix_only=stop_on_limit, log=log):
                    truncated = True
                    if stop_on_limit:
                        _kill_group(process.pid)

        readers = [asyncio.create_task(read(process.stdout, output)), asyncio.create_task(read(process.stderr, errors))]
        timed_out = False
        try:
            async with asyncio.timeout(timeout):
                await process.wait()
                await asyncio.gather(*readers)
        except TimeoutError:
            timed_out = True
        finally:
            _kill_group(process.pid)
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(process.wait(), *readers, return_exceptions=True), 1)
            stdout = output.decode("utf-8", "replace")
            stderr = errors.decode("utf-8", "replace")
            if call is not None and call.name == "bash":
                with self.lock:
                    call.status.update(
                        stdout=stdout, stderr=stderr, exit_code=process.returncode,
                        timed_out=timed_out, output_truncated=truncated,
                    )
        return _ProcessOutput(stdout, process.returncode, truncated, timed_out, stderr,
                              log=log.decode("utf-8", "replace") if truncated else "")


def _path_chain(path: str) -> tuple[PurePosixPath, ...]:
    file = PurePosixPath(path)
    return (file, *file.parents)


class RunnerServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], root: Path, account: pwd.struct_passwd | None = None):
        self.runner = Runner(root, account)
        super().__init__(address, RunnerHandler)

    def server_close(self):
        self.runner.close()
        super().server_close()


class RunnerHandler(BaseHTTPRequestHandler):
    server: RunnerServer

    def setup(self) -> None:
        self.request.settimeout(20)
        super().setup()

    def log_message(self, *args: Any) -> None:
        pass

    def _reply(self, status: int, value: Any) -> None:
        data = json.dumps(value, separators=(",", ":")).encode("utf-8")
        with suppress(OSError):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

    def _token(self) -> str:
        value = self.headers.get("Authorization", "")
        token = value.removeprefix("Bearer ")
        if token == value or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
            raise RequestError(401, "Runner authentication is required.")
        return token

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise RequestError(400, "Invalid request length.") from None
        if length <= 0:
            raise RequestError(400, "A JSON body is required.")
        if length > MAX_REQUEST_BYTES:
            raise RequestError(413, "The request exceeds the runner size limit.")
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError):
            raise RequestError(400, "Invalid JSON body.") from None
        if not isinstance(body, dict):
            raise RequestError(400, "A JSON object is required.")
        return body

    @staticmethod
    def _identifier(value: Any) -> str:
        if not isinstance(value, str) or not CALL_ID.fullmatch(value):
            raise RequestError(400, "Invalid tool call ID.")
        return value

    def _route(self) -> Any:
        if self.command == "GET" and self.path == "/health":
            return health()
        token = self._token()
        runner = self.server.runner
        while self.path.startswith("/workspaces/"):
            identifier, _, rest = self.path.removeprefix("/workspaces/").partition("/")
            runner = runner.child(token, identifier)
            self.path = "/" + rest
        if self.command == "GET":
            if self.path == "/workspace":
                return runner.workspace(token)
            if self.path.startswith("/calls/"):
                return runner.status(token, self._identifier(self.path.removeprefix("/calls/")))
        elif self.command == "POST" and self.path in {
            "/initialize", "/prepare", "/execute", "/cancel", "/process", "/end_task", "/fork", "/merge", "/discard",
            "/import",
        }:
            with runner.lock:
                if self.path != "/initialize" or runner.token is not None:
                    runner._authorize(token)
            body = self._body()
            if self.path in {"/fork", "/merge", "/discard", "/import"}:
                identifier = body.get("workspace_id")
                if not isinstance(identifier, str) or not WORKSPACE_ID.fullmatch(identifier):
                    raise RequestError(400, "Invalid workspace ID.")
                if self.path == "/fork":
                    return runner.fork(token, identifier, body.get("readonly"))
                if self.path == "/merge":
                    return runner.merge(token, identifier)
                if self.path == "/import":
                    source = body.get("source")
                    if not isinstance(source, str) or not WORKSPACE_ID.fullmatch(source):
                        raise RequestError(400, "Invalid prerequisite ID.")
                    return runner.import_workspace(token, identifier, source)
                return runner.discard(token, identifier)
            if self.path == "/initialize":
                return runner.initialize(token, body)
            if self.path == "/process":
                return runner.process(token, body)
            if self.path == "/end_task":
                return runner.end_task(token, body)
            identifier = self._identifier(body.get("call_id"))
            if self.path == "/prepare":
                return runner.prepare(token, identifier, body)
            if self.path == "/execute":
                return runner.execute(token, identifier)
            return runner.cancel(token, identifier)
        raise RequestError(404, "Unknown runner endpoint.")

    def do_GET(self) -> None:
        try:
            self._reply(200, self._route())
        except RequestError as error:
            self._reply(error.status, {"error": str(error)})
        except WorkspaceToolError as error:
            self._reply(400, {"error": str(error)})
        except WorkspaceError as error:
            self._reply(409, {"error": str(error)})
        except OSError:
            self._reply(409, {"error": "The workspace could not be accessed."})

    do_POST = do_GET


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--workspace", type=Path, default=Path("/workspaces/project"))
    parser.add_argument("--user", default="cipher")
    options = parser.parse_args()
    account = pwd.getpwnam(options.user)
    if os.geteuid() != 0 or account.pw_uid == 0:
        parser.error("Run the service as root with a separate unprivileged workspace user.")
    server = RunnerServer((options.host, options.port), options.workspace, account)
    with server:
        server.serve_forever()


if __name__ == "__main__":
    main()
