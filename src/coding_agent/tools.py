"""Workspace operations and the previews required before applying changes."""

from __future__ import annotations

import asyncio
import difflib
import io
import os
import shutil
import signal
import stat
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from time import monotonic_ns
from typing import Any, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_ai.tools import ToolDefinition

MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_BYTES = 32 * 1024
MAX_LOG_BYTES = 256 * 1024
MAX_PREVIEW_BYTES = 64 * 1024


class WorkspaceToolError(ValueError):
    """A tool request failed and can be revised by the model."""


class ToolArgumentError(WorkspaceToolError):
    """Invalid tool arguments prevented the request from running."""


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Read(_Arguments):
    path: str = Field(min_length=1, description="Workspace-relative file path.")
    start_line: int = Field(default=1, ge=1, description="First line to read, starting at 1.")
    line_count: int = Field(default=200, ge=1, le=1000)


class _Search(_Arguments):
    pattern: str = Field(min_length=1, max_length=4096)
    path: str = Field(default=".", min_length=1, description="Workspace-relative search path.")
    limit: int = Field(default=50, ge=1, le=200)


class _Write(_Arguments):
    path: str = Field(min_length=1, description="Workspace-relative file path.")
    content: str = Field(max_length=MAX_TEXT_BYTES, description="Complete UTF-8 file content.")


class _Edit(_Arguments):
    path: str = Field(min_length=1, description="Workspace-relative file path.")
    old_text: str = Field(min_length=1, max_length=MAX_TEXT_BYTES)
    new_text: str = Field(max_length=MAX_TEXT_BYTES)


class _LogPage(_Arguments):
    log_id: str = Field(min_length=1, max_length=32)
    offset: int = Field(default=0, ge=0, description="Character offset within the retained command log.")


class _Bash(_Arguments):
    command: str = Field(min_length=1, max_length=8192)
    cwd: str = Field(default=".", min_length=1, description="Workspace-relative working directory.")
    timeout_seconds: int = Field(default=60, ge=1, le=120)


class _LocalBash(_Bash):
    network: bool = Field(
        default=False,
        description="Request internet access for this command only, including dependency downloads. Requires approval.",
    )


_WORKSPACE_TOOLS = {
    "command_output": (_LogPage, "Read another page of a truncated Bash log.", "_prepare_log"),
    "read": (_Read, "Read numbered lines from a UTF-8 file.", "_prepare_read"),
    "grep": (_Search, "Search files for a regular expression and return matching lines.", "_prepare_grep"),
    "glob": (_Search, "Find files by a glob such as **/*.py.", "_prepare_glob"),
    "write": (_Write, "Create or replace a UTF-8 file after user approval.", "_prepare_write"),
    "edit": (_Edit, "Replace a unique occurrence of exact text after user approval.", "_prepare_edit"),
    "bash": (_Bash, "Run a Bash command on the host after user approval.", "_prepare_bash"),
}


def workspace_tool_definitions(*, local: bool = False) -> list[ToolDefinition]:
    """Describe the tool catalog without accessing a workspace."""
    from .feedback.providers.runtime import RUNTIME_TOOLS

    definitions = []
    for name, (schema, description, *_) in {**_WORKSPACE_TOOLS, **RUNTIME_TOOLS}.items():
        if local and name == "bash":
            schema = _LocalBash
            description = "Run a command inside the Local sandbox. Network access is disabled by default."
        parameters = schema.model_json_schema()
        parameters.pop("title", None)
        if local and name in {"read", "write", "edit"}:
            parameters["properties"]["path"]["description"] = (
                "Workspace-relative file path. An absolute path outside the workspace needs one-time approval."
            )
        for field in parameters["properties"].values():
            field.pop("title", None)
            field.pop("default", None)
        definitions.append(ToolDefinition(
            name=name,
            description=description,
            parameters_json_schema=parameters,
            strict=False,
        ))
    return definitions


@dataclass(frozen=True)
class PreparedTool:
    approval: str | None
    _action: Callable[[], Awaitable[str]]
    auto_eligible: bool = False

    async def execute(self) -> str:
        try:
            return await self._action()
        except OSError as exc:
            raise WorkspaceToolError(exc.strerror or str(exc)) from exc


@dataclass(frozen=True)
class _FileSnapshot:
    data: bytes
    info: os.stat_result

    def same_version(self, other: _FileSnapshot | None) -> bool:
        return (
            other is not None
            and self.info.st_dev == other.info.st_dev
            and self.info.st_ino == other.info.st_ino
            and self.info.st_mtime_ns == other.info.st_mtime_ns
            and self.info.st_ctime_ns == other.info.st_ctime_ns
            and self.data == other.data
        )


@dataclass(frozen=True)
class _ProcessOutput:
    stdout: str
    exit_code: int | None
    truncated: bool
    timed_out: bool
    stderr: str = ""
    duration_ms: int = 0
    log: str = ""

    @property
    def text(self) -> str:
        return self.stdout + self.stderr


class CommandResult(str):
    """Keep the tool's text contract while exposing process facts to the harness."""

    def __new__(cls, text: str, output: _ProcessOutput, changes: list[dict] | None = None):
        result = super().__new__(cls, text)
        result.stdout = output.stdout
        result.stderr = output.stderr
        result.exit_code = output.exit_code
        result.duration_ms = output.duration_ms
        result.truncated = output.truncated
        result.timed_out = output.timed_out
        result.changes = changes or []
        return result


class _ProcessRunner(Protocol):
    async def __call__(
        self, argv: list[str], cwd: Path, timeout: int, *, stop_on_limit: bool = False,
    ) -> _ProcessOutput: ...


class WorkspaceTools:
    private_tool_names = frozenset({"bash", "command_output", "service", "verify_http", "browser", "terminal"})

    def __init__(
        self, root: Path, *, process_runner: _ProcessRunner | None = None,
        file_owner: tuple[int, int] | None = None, runtime=None, single_link: bool = False,
    ):
        self._run_process = process_runner or _run
        self._logs: dict[str, str] = {}
        self._file_owner = file_owner
        self._single_link = single_link
        self.root = root.resolve(strict=True)
        info = self.root.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise WorkspaceToolError("Workspace must be a directory.")
        self._identity = (info.st_dev, info.st_ino)
        from .feedback.providers.runtime import RuntimeTools
        from .feedback.execution.processes import ProcessManager

        self.runtime = runtime or RuntimeTools(ProcessManager(self.root))

    @property
    def definitions(self) -> list[ToolDefinition]:
        return workspace_tool_definitions(local=True)

    async def prepare(self, name: str, arguments: dict[str, Any]) -> PreparedTool:
        from .feedback.providers.runtime import RUNTIME_TOOLS

        try:
            if name in RUNTIME_TOOLS:
                return self.runtime.prepare(name, arguments)
            if name not in _WORKSPACE_TOOLS:
                raise WorkspaceToolError(f"Unknown tool {name!r}.")
            schema, _, method = _WORKSPACE_TOOLS[name]
            prepare = getattr(self, method)
            return prepare(schema.model_validate(arguments))
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(map(str, error['loc'])) or 'arguments'}: {error['msg']}"
                for error in exc.errors(include_url=False, include_input=False)
            )
            raise WorkspaceToolError(f"Invalid {name} arguments. {details}") from exc
        except OSError as exc:
            raise WorkspaceToolError(exc.strerror or str(exc)) from exc

    def _prepare_read(self, args: _Read) -> PreparedTool:
        path = self._relative_path(args.path)

        async def read() -> str:
            content = self._decode(self._require_file(path).data)
            lines = content.removesuffix("\n").split("\n") if content else []
            start = args.start_line - 1
            selected = lines[start : start + args.line_count]
            if not selected:
                return f"{path} has {len(lines)} lines."
            numbered = "\n".join(
                f"{number}: {line}" for number, line in enumerate((line.rstrip("\r") for line in selected), args.start_line)
            )
            return f"{path} ({len(lines)} lines)\n{_limit_output(numbered)}"

        return PreparedTool(None, read)

    def _prepare_grep(self, args: _Search) -> PreparedTool:
        return self._prepare_search(args, files_only=False)

    def _prepare_glob(self, args: _Search) -> PreparedTool:
        return self._prepare_search(args, files_only=True)

    def _prepare_search(
        self, args: _Search, *, files_only: bool, runner: _ProcessRunner | None = None,
    ) -> PreparedTool:
        path = self._relative_path(args.path, allow_root=True)
        if "\x00" in args.pattern:
            raise WorkspaceToolError("Search patterns cannot contain a NUL character.")

        async def search() -> str:
            self._check_path(path, directory=files_only)
            options = ["--no-config", "--no-follow", "--no-ignore-parent", "--no-ignore-global"]
            if files_only:
                options.extend(["--files", "--null", "--glob", args.pattern])
            else:
                options.extend([
                    "--line-number", "--with-filename", "--color", "never", "--max-filesize", "2M",
                    "--max-columns", "500", "--max-columns-preview", "--max-count", str(args.limit + 1),
                    "--regexp", args.pattern,
                ])
            options.extend(["--iglob", "!.env"])
            search_path = "./-" if path == Path("-") else str(path)
            executable = "rg" if runner else _host_executable("rg")
            result = await (runner or self._run_process)(
                [executable, *options, "--", search_path], self.root, 10, stop_on_limit=True,
            )
            if result.timed_out:
                raise WorkspaceToolError("Search timed out. Narrow the search path or pattern.")
            if not result.truncated and result.exit_code not in (0, 1):
                raise WorkspaceToolError(result.text.strip() or f"Search exited with code {result.exit_code}.")
            delimiter = "\x00" if files_only else "\n"
            entries = result.text.split(delimiter)
            if result.truncated or entries[-1] == "":
                entries.pop()
            if not entries and not result.truncated:
                return "No matches."
            suffix = "\n[Search output truncated]" if result.truncated or len(entries) > args.limit else ""
            return "\n".join(entry.removeprefix("./").replace("\n", "\\n") for entry in entries[:args.limit]) + suffix

        return PreparedTool(None, search)

    def _prepare_write(self, args: _Write) -> PreparedTool:
        path = self._relative_path(args.path, for_write=True)
        return self._prepare_change(path, self._read_snapshot(path), args.content)

    def _prepare_edit(self, args: _Edit) -> PreparedTool:
        path = self._relative_path(args.path, for_write=True)
        before = self._require_file(path)
        text = self._decode(before.data)
        old_text, new_text = args.old_text, args.new_text
        if "\r\n" in text and text.count("\r\n") == text.count("\n"):
            old_text = _use_crlf(old_text)
            new_text = _use_crlf(new_text)
        start = text.find(old_text)
        if start < 0:
            raise WorkspaceToolError("The old text was not found. Read the file and try again.")
        if text.find(old_text, start + 1) >= 0:
            raise WorkspaceToolError("The old text matches more than once. Include more surrounding text.")
        return self._prepare_change(path, before, text[:start] + new_text + text[start + len(old_text):])

    def _prepare_change(self, path: Path, before: _FileSnapshot | None, content: str) -> PreparedTool:
        if "\x00" in content:
            raise WorkspaceToolError("File content cannot contain a NUL character.")
        try:
            data = content.encode("utf-8")
        except UnicodeError as exc:
            raise WorkspaceToolError("File content must be valid UTF-8.") from exc
        if len(data) > MAX_TEXT_BYTES:
            raise WorkspaceToolError("File content exceeds the 2 MiB text tool limit.")
        old_text = self._decode(before.data) if before is not None else ""
        preview = _diff(path, old_text, content, is_new=before is None)
        if len(preview.encode("utf-8")) > MAX_PREVIEW_BYTES:
            raise WorkspaceToolError("The approval preview exceeds 64 KiB. Propose a smaller change.")

        async def apply_change() -> str:
            with self._directory(path.parent, create=before is None) as parent:
                self._check_version(parent, path.name, before)
                if before is not None and before.data == data:
                    return f"{path} already has the requested content."
                temporary = f".coding-agent-{uuid4().hex}.tmp"
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
                descriptor = os.open(temporary, flags, 0o666, dir_fd=parent)
                try:
                    with os.fdopen(descriptor, "wb") as stream:
                        stream.write(data)
                        if self._file_owner is not None:
                            os.fchown(stream.fileno(), *self._file_owner)
                        if before is not None:
                            os.fchmod(stream.fileno(), before.info.st_mode & 0o777)
                    self._check_version(parent, path.name, before)
                    if before is None:
                        try:
                            os.link(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                        except FileExistsError as exc:
                            raise WorkspaceToolError("The file was created while awaiting approval. Review a new diff.") from exc
                    else:
                        os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(temporary, dir_fd=parent)
            return f"{'Created' if before is None else 'Updated'} {path} ({len(data)} bytes)."

        return PreparedTool(preview, apply_change)

    def clear_logs(self) -> None:
        self._logs.clear()

    def _prepare_log(self, args: _LogPage) -> PreparedTool:
        async def read() -> str:
            log = self._logs.get(args.log_id)
            if log is None:
                raise WorkspaceToolError("This command log is no longer available.")
            end = min(args.offset + 8192, len(log))
            return log[args.offset:end] + (f"\nNext offset={end}" if end < len(log) else "")
        return PreparedTool(None, read)

    def _prepare_bash(self, args: _Bash, *, runner: _ProcessRunner | None = None) -> PreparedTool:
        if not args.command.strip() or "\x00" in args.command:
            raise WorkspaceToolError("A nonempty Bash command without NUL characters is required.")
        cwd = self._relative_path(args.cwd, allow_root=True)
        with self._directory(cwd) as directory:
            approved_directory = os.fstat(directory)
        executable = "/bin/bash" if runner else _host_executable("bash")
        absolute_cwd = self.root / cwd
        preview = f"Host Bash in {absolute_cwd}\n\n{args.command}"

        async def bash() -> str:
            with self._directory(cwd) as directory:
                if not os.path.samestat(approved_directory, os.fstat(directory)):
                    raise WorkspaceToolError("The working directory changed while awaiting approval.")
            output = await (runner or self._run_process)(
                [executable, "--noprofile", "--norc", "-c", args.command],
                absolute_cwd,
                args.timeout_seconds,
            )
            status = f"Timed out after {args.timeout_seconds}s" if output.timed_out else f"Exit code {output.exit_code}"
            suffix = "\n[Output truncated]" if output.truncated else ""
            if output.truncated and output.log:
                key = uuid4().hex
                if len(self._logs) >= 4:
                    self._logs.pop(next(iter(self._logs)))
                self._logs[key] = output.log
                suffix += f"\ncommand_output log_id={key} ({len(output.log)} chars retained)"
            return CommandResult(f"{status}\n{output.text}{suffix}".rstrip(), output)

        return PreparedTool(preview, bash)

    @staticmethod
    def _relative_path(value: str, *, allow_root: bool = False, for_write: bool = False) -> Path:
        path = Path(value)
        if path.is_absolute() or ".." in path.parts or "\x00" in value:
            raise WorkspaceToolError("Use a relative path within the workspace without any '..' segments.")
        if not allow_root and path == Path("."):
            raise WorkspaceToolError("A workspace-relative file path is required.")
        if any(component.lower() == ".env" for component in path.parts):
            raise WorkspaceToolError("The local .env credentials file is reserved for provider configuration.")
        if for_write and (".cipher", "memory") in pairwise(map(str.lower, path.parts)):
            raise WorkspaceToolError("Use /memory to review suggestions or edit the Markdown files manually.")
        return path

    def _check_path(self, path: Path, *, directory: bool) -> None:
        if directory or path == Path("."):
            with self._directory(path):
                return
        with self._directory(path.parent) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise WorkspaceToolError("Choose a regular file or directory within the workspace.")

    @contextmanager
    def _directory(self, path: Path, *, create: bool = False) -> Iterator[int]:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open(self.root, flags)
        try:
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) != self._identity:
                raise WorkspaceToolError("The workspace directory changed. Start a new session.")
            for component in path.parts:
                try:
                    child = os.open(component, flags, dir_fd=descriptor)
                except FileNotFoundError:
                    if not create:
                        raise
                    created = False
                    try:
                        os.mkdir(component, dir_fd=descriptor)
                        created = True
                    except FileExistsError:
                        pass
                    child = os.open(component, flags, dir_fd=descriptor)
                    if created and self._file_owner is not None:
                        try:
                            os.fchown(child, *self._file_owner)
                        except OSError:
                            os.close(child)
                            raise
                os.close(descriptor)
                descriptor = child
            yield descriptor
        finally:
            os.close(descriptor)

    def _read_snapshot(self, path: Path) -> _FileSnapshot | None:
        try:
            with self._directory(path.parent) as parent:
                return self._snapshot_in(parent, path.name)
        except FileNotFoundError:
            return None

    def _require_file(self, path: Path) -> _FileSnapshot:
        snapshot = self._read_snapshot(path)
        if snapshot is None:
            raise WorkspaceToolError(f"File {path} does not exist.")
        return snapshot

    def _snapshot_in(self, parent: int, name: str) -> _FileSnapshot | None:
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise WorkspaceToolError("File operations require a regular file.")
            if self._single_link and info.st_nlink != 1:
                raise WorkspaceToolError("Cannot access a hard-linked file.")
            data = stream.read(MAX_TEXT_BYTES + 1)
        if len(data) > MAX_TEXT_BYTES:
            raise WorkspaceToolError("This file exceeds the 2 MiB text tool limit.")
        return _FileSnapshot(data, info)

    def _check_version(self, parent: int, name: str, before: _FileSnapshot | None) -> None:
        current = self._snapshot_in(parent, name)
        if (before is None and current is not None) or (before is not None and not before.same_version(current)):
            raise WorkspaceToolError("The file changed while awaiting approval. Review a new diff.")

    @staticmethod
    def _decode(data: bytes) -> str:
        if b"\x00" in data:
            raise WorkspaceToolError("File operations require UTF-8 text.")
        try:
            return data.decode("utf-8")
        except UnicodeError as exc:
            raise WorkspaceToolError("File operations require UTF-8 text.") from exc


def _use_crlf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def _diff(path: Path, old_text: str, content: str, *, is_new: bool) -> str:
    changes = difflib.unified_diff(
        list(io.StringIO(old_text, newline="\n")),
        list(io.StringIO(content, newline="\n")),
        fromfile="/dev/null" if is_new else f"a/{path}",
        tofile=f"b/{path}",
    )
    lines = []
    for line in changes:
        if line.endswith("\n"):
            lines.append(line)
        else:
            lines.extend((line + "\n", "\\ No newline at end of file\n"))
    if not lines:
        lines.append("Create an empty file." if is_new else "No content changes.")
    return f"{path}\n\n{''.join(lines)}".rstrip("\n")


def _limit_output(text: str) -> str:
    data = text.encode("utf-8")
    if len(data) <= MAX_OUTPUT_BYTES:
        return text
    return data[:MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore") + "\n[Output truncated]"


def _host_executable(name: str) -> str:
    search_path = os.pathsep.join(path for path in os.get_exec_path() if os.path.isabs(path))
    executable = shutil.which(name, path=search_path)
    if executable is None:
        raise WorkspaceToolError(f"Install {name} on the host and make it available in PATH.")
    return executable


def _capture(buffer: bytearray, chunk: bytes, *, prefix_only: bool, log: bytearray | None = None) -> bool:
    """Keep search prefixes intact and retain the most recent command output."""
    buffer.extend(chunk)
    if not prefix_only and log is not None and len(log) < MAX_LOG_BYTES:
        log.extend(chunk[:MAX_LOG_BYTES - len(log)])
    if len(buffer) <= MAX_OUTPUT_BYTES:
        return False
    if prefix_only:
        del buffer[MAX_OUTPUT_BYTES:]
    else:
        half = MAX_OUTPUT_BYTES // 2
        del buffer[half:-half]
    return True


async def _run(
    argv: list[str], cwd: Path, timeout: int, *, stop_on_limit: bool = False,
    sandbox_env: dict[str, str] | None = None,
) -> _ProcessOutput:
    allowed_environment = (
        "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "TMP", "TEMP",
        "VIRTUAL_ENV", "CARGO_HOME", "RUSTUP_HOME", "GOROOT", "GOPATH", "JAVA_HOME", "SDKROOT",
    )
    env = sandbox_env if sandbox_env is not None else {
        name: os.environ[name] for name in allowed_environment if name in os.environ
    }
    started = monotonic_ns()
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None and process.stderr is not None
    truncated = False

    log = bytearray()

    async def drain(stream: asyncio.StreamReader, data: bytearray) -> None:
        nonlocal truncated
        while chunk := await stream.read(8192):
            if _capture(data, chunk, prefix_only=stop_on_limit, log=log) and not truncated:
                truncated = True
                if stop_on_limit:
                    _kill_group(process.pid)

    stdout, stderr = bytearray(), bytearray()
    readers = [asyncio.create_task(drain(process.stdout, stdout)),
               asyncio.create_task(drain(process.stderr, stderr))]
    timed_out = False
    try:
        async with asyncio.timeout(timeout):
            await process.wait()
            await asyncio.gather(*readers)
    except TimeoutError:
        timed_out = True
    finally:
        if sandbox_env is not None or process.returncode is None or timed_out or any(not r.done() or r.cancelled() for r in readers):
            _kill_group(process.pid)
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(process.wait(), *readers, return_exceptions=True), 1)
    return _ProcessOutput(
        stdout.decode("utf-8", errors="replace"), process.returncode, truncated, timed_out,
        stderr.decode("utf-8", errors="replace"), (monotonic_ns() - started) // 1_000_000,
        log.decode("utf-8", errors="replace") if truncated else "",
    )


def _kill_group(pid: int) -> None:
    with suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)
