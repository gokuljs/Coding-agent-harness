"""Run Cipher's workspace tools through one AWS Lambda MicroVM."""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from pydantic_ai.tools import ToolDefinition

from coding_agent.feedback.execution.remote import RemoteProcesses
from coding_agent.microvm_access import UploadAccess, UploadDenied
from coding_agent.microvm_config import approved, selected
from coding_agent.microvm_patch import WorkspacePatch, build_patch
from coding_agent.microvm_policy import ISOLATION_REQUIRED, PROCESS_TOOLS, READ_TOOLS, routine
from coding_agent.microvm_registry import personal_registries
from coding_agent.microvm_search import prepare_search
from coding_agent.microvm_workspace import MAX_WORKSPACE_FILES, WorkspaceError, decode_manifest, managed_memory, path_parts
from coding_agent.sandbox_status import sandbox_status
from coding_agent.tools import CommandResult, PreparedTool, _ProcessOutput, workspace_tool_definitions


_RUNNER_PORT = 8080
_TOKEN_MINUTES = 5
_HEARTBEAT_SECONDS = 30
_VM_IDLE_SECONDS = 300
_VM_LIFETIME_SECONDS = 4 * 60 * 60
_COMMAND_STATUS_SECONDS = 180
_MAX_RESPONSE_BYTES = 128 * 1024 * 1024
_Request = Callable[[str, str, str, str, dict[str, Any] | None], dict[str, Any]]


class RemoteError(RuntimeError):
    """The MicroVM could not complete an operation."""


class IsolationUnavailable(RemoteError):
    """The runner cannot safely start a process for this session."""


class RemoteHTTPError(RemoteError):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


class RemoteConnectionError(RemoteError):
    """A runner response could not be read."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(
    endpoint: str, aws_token: str, control_token: str, path: str, data: dict[str, Any] | None,
) -> dict[str, Any]:
    request = Request(
        endpoint + path, None if data is None else json.dumps(data).encode(),
        headers={
            "Authorization": f"Bearer {control_token}",
            "X-aws-proxy-auth": aws_token,
            "Content-Type": "application/json",
        },
    )
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        timeout = 150 if path.endswith(("/initialize", "/workspace", "/fork", "/merge", "/discard", "/import")) else 10
        with opener.open(request, timeout=timeout) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        with error:
            body = error.read(4096)
        message = f"Runner returned HTTP {error.code}."
        if error.code in (400, 409, 413):
            with suppress(ValueError, AttributeError):
                detail = json.loads(body).get("error")
                if isinstance(detail, str):
                    message = detail[:1000]
        raise RemoteHTTPError(error.code, message) from None
    except (URLError, OSError):
        raise RemoteConnectionError("Could not reach the MicroVM runner.") from None
    if len(body) > _MAX_RESPONSE_BYTES:
        raise RemoteError("Runner response exceeds the size limit.")
    try:
        result = json.loads(body)
    except (ValueError, RecursionError):
        raise RemoteConnectionError("The MicroVM runner returned invalid JSON.") from None
    if not isinstance(result, dict):
        raise RemoteError("The MicroVM runner returned an invalid response.")
    return result


@dataclass
class RemoteTool:
    registry: MicroVMTools
    call_id: str
    approval: str | None
    label: str
    share_screenshot: bool = False
    auto_eligible: bool = False

    async def execute(self) -> str:
        return await self.registry.execute(self.call_id, self.label, share_screenshot=self.share_screenshot)


@dataclass
class RemotePatch:
    registry: MicroVMTools
    patch: WorkspacePatch
    snapshot: list[dict[str, Any]]

    @property
    def file_count(self) -> int:
        return self.patch.file_count

    @property
    def preview(self) -> str:
        return self.patch.preview

    async def apply(self) -> None:
        await self.registry.active_workspace()
        if self.snapshot != await self.registry.snapshot_files():
            raise RemoteError("Guest files changed during review. Review the updated patch before applying it.")
        job = asyncio.create_task(asyncio.to_thread(self.patch.apply, self.registry.root,
                                                   expected_root=self.registry.root_identity))
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            await job
            raise
        self.registry.baseline = self.snapshot


class MicroVMTools:
    def __init__(
        self, root: Path, region: str, image: str, version: str, *,
        aws: Any = None, request: _Request = _request,
        activity: Callable[[str, str], None] | None = None,
    ) -> None:
        self.root = root.resolve(strict=True)
        self.root_identity = self.root.stat()
        if not self.root.is_dir():
            raise ValueError("Choose an existing workspace directory.")
        self.region = region
        self.image = image
        self.version = version
        self.original_workspace = self.root
        self.request_upload = None
        self._access: UploadAccess | None = None
        self.profile = None
        self.aws_profile = ""
        self.vm_id: str | None = None
        self.original_upload: list[dict[str, Any]] = []
        self.baseline: list[dict[str, Any]] = []
        self._aws = aws
        self.activity = activity
        self._request = request
        self._endpoint = ""
        self._control_token = secrets.token_urlsafe(32)
        self._token: str | None = None
        self._token_until = 0.0
        self._token_lock = asyncio.Lock()
        self._launch: asyncio.Task[None] | None = None
        self._launch_waiters = 0
        self._run_requested = False
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._closed = False
        self._launch_token = uuid4().hex
        self._trusted_image = True
        self._isolated = False
        self.isolation_error = ISOLATION_REQUIRED
        self.spending = None
        self._parent: MicroVMTools | None = None
        self._workspace_id: str | None = None
        self._readonly = False
        self.processes = RemoteProcesses(self._commands_ready, self._send)

    @classmethod
    def configured(
        cls, root: Path, settings: Mapping[str, str], *, activity: Callable[[str, str], None] | None = None,
    ) -> MicroVMTools:
        _, deployment = approved(root)
        if deployment:
            name = selected(root, deployment)
            pin = deployment["pins"][name]
            tools = cls(root, deployment["region"], pin["image"], pin["version"], activity=activity)
            tools.profile = None if name == "single" else name
            tools.aws_profile = deployment["profile"]
            return tools
        # Older callers can provide an image for manual review, never automatic trust.
        image = settings.get("CIPHER_MICROVM_IMAGE_ARN", "")
        version = settings.get("CIPHER_MICROVM_IMAGE_VERSION", "")
        parts = image.split(":", 5)
        if len(parts) != 6 or parts[0] != "arn" or parts[2] != "lambda" or not parts[5].startswith("microvm-image:"):
            raise ValueError("Configure an AWS image in /sandbox or set CIPHER_MICROVM_IMAGE_ARN.")
        region = settings.get("CIPHER_MICROVM_REGION") or parts[3]
        if not region or region != parts[3] or not version:
            raise ValueError("Set CIPHER_MICROVM_IMAGE_VERSION and use the image's AWS region.")
        tools = cls(root, region, image, version, activity=activity)
        tools._trusted_image = False
        return tools

    @property
    def automatic_ready(self) -> bool:
        return self._trusted_image and self._isolated and not self._closed

    def require_trusted_image(self) -> None:
        if not self._trusted_image:
            raise ValueError("Pin the MicroVM image ARN and version in /sandbox or the shell for unattended runs.")

    def report(self, label: str, text: str) -> None:
        if self.activity is not None:
            self.activity(label, text)

    def upload_access(self) -> UploadAccess:
        destination = f"{self.image} · version {self.version} · AWS profile {self.aws_profile or 'default credentials'}"
        return UploadAccess(self.original_workspace, self.root, destination)

    @property
    def definitions(self):
        definitions = workspace_tool_definitions()
        for tool in definitions:
            if tool.name == "bash":
                tool.description = (
                    "Run a shell command inside the MicroVM. Package managers use the approved mirror. "
                    "For internet requests use verify_http. To remove an existing entry use delete."
                )
        definitions.append(ToolDefinition(
            name="delete", description="Ask to remove one guest file or empty directory.",
            parameters_json_schema={"type": "object", "properties": {"path": {"type": "string"}},
                                   "required": ["path"], "additionalProperties": False}, strict=False,
        ))
        return [tool for tool in definitions if not self._readonly or tool.name in READ_TOOLS]

    def _client(self):
        if self._aws is None:
            import boto3
            from botocore.config import Config

            session = boto3.Session(profile_name=self.aws_profile) if self.aws_profile else boto3
            self._aws = session.client(
                "lambda-microvms", region_name=self.region,
                config=Config(connect_timeout=5, read_timeout=8, retries={"total_max_attempts": 2}),
            )
        return self._aws

    async def _aws_call(self, operation: str, **params):
        def call():
            return getattr(self._client(), operation)(**params)

        try:
            return await asyncio.to_thread(call)
        except Exception as error:
            response = getattr(error, "response", {})
            code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
            raise RemoteError(f"AWS {operation} failed ({code or type(error).__name__}).") from None

    async def _endpoint_token(self) -> str:
        async with self._token_lock:
            if self._token is None or monotonic() >= self._token_until:
                response = await self._aws_call(
                    "create_microvm_auth_token", microvmIdentifier=self.vm_id,
                    expirationInMinutes=_TOKEN_MINUTES, allowedPorts=[{"port": _RUNNER_PORT}],
                )
                self._token = response["authToken"]["X-aws-proxy-auth"]
                self._token_until = monotonic() + (_TOKEN_MINUTES - 1) * 60
            return self._token

    async def _send(self, path: str, data: dict[str, Any] | None = None):
        if self._parent is not None:
            if self._closed or self._parent._closed:
                raise RemoteError("This guest workspace is closed.")
            return await self._parent._send(f"/workspaces/{self._workspace_id}{path}", data)
        token = await self._endpoint_token()
        # Merge checks can copy local source into a guest fork. Permission
        # may have changed while waiting for a fresh endpoint token.
        fork_write = (path.startswith("/workspaces/") and path.endswith("/prepare")
                      and data and data.get("name") in ("write", "edit"))
        if path == "/initialize" or fork_write:
            if self._access is None or self._closed:
                raise RemoteError("Sandbox upload cancelled.")
            self._access.check()
        return await asyncio.to_thread(self._request, self._endpoint, token, self._control_token, path, data)

    async def _start(self) -> None:
        sandbox_status(self, "checking")
        try:
            await self._initialize()
        finally:
            if not self._closed:
                sandbox_status(self, "verified" if self._isolated else "blocked")

    async def _initialize(self) -> None:
        from coding_agent.microvm_workspace import collect_workspace

        self._access = self.upload_access()
        await self._access.authorize(self.request_upload)
        lifetime = self.spending.guest_lifetime(_VM_LIFETIME_SECONDS) if self.spending else _VM_LIFETIME_SECONDS
        registries = await asyncio.to_thread(personal_registries, self.root) if self._trusted_image else {}
        self._access.check()
        self.original_upload = await asyncio.to_thread(collect_workspace, self.root)
        # /apply advances the local patch baseline, never the original review snapshot.
        self.baseline = [dict(item) for item in self.original_upload]
        if self._closed:
            raise RemoteError("This MicroVM session is closed.")
        self._access.check()
        prefix = f"arn:{self.image.split(':')[1]}:lambda:{self.region}:aws:network-connector:aws-network-connector:"
        self._run_requested = True
        response = await self._aws_call(
            "run_microvm", imageIdentifier=self.image, imageVersion=self.version, clientToken=self._launch_token,
            ingressNetworkConnectors=[prefix + "HTTP_INGRESS"],
            egressNetworkConnectors=[prefix + "INTERNET_EGRESS"], logging={"disabled": {}},
            idlePolicy={"maxIdleDurationSeconds": _VM_IDLE_SECONDS, "suspendedDurationSeconds": 0, "autoResumeEnabled": False},
            maximumDurationInSeconds=lifetime,
        )
        self.vm_id = response["microvmId"]
        if self.spending:
            self.spending.guest_started(lifetime)
        self.report("Sandbox launched", f"{self.vm_id} · image {self.version}")
        endpoint = response["endpoint"]
        self._endpoint = endpoint if endpoint.startswith("https://") else f"https://{endpoint}"
        value = urlsplit(self._endpoint)
        if (
            not value.hostname or not value.hostname.endswith((".on.aws", ".amazonaws.com", ".amazonaws.com.cn"))
            or value.netloc != value.hostname or value.path not in ("", "/") or value.query or value.fragment
        ):
            raise RemoteError("AWS returned an invalid MicroVM endpoint.")
        self._endpoint = self._endpoint.rstrip("/")
        deadline = monotonic() + 45
        while not self._closed and monotonic() < deadline:
            try:
                health = await self._send("/health")
                if health.get("ready") is True:
                    break
            except RemoteError:
                pass
            await asyncio.sleep(0.5)
        else:
            raise RemoteError("The MicroVM runner did not become ready.")
        if self.profile:
            required = {
                "cipher-base": [], "cipher-fullstack": ["go", "python", "rust", "web"],
            }.get(self.profile, [self.profile.removeprefix("cipher-")])
            layers = health.get("layers")
            if (health.get("profile") != self.profile or not isinstance(layers, list)
                    or not all(isinstance(name, str) for name in layers) or sorted(layers) != required):
                raise RemoteError("The guest does not match the approved profile and capabilities.")
        info = await self._send("/initialize", {"files": self.baseline, "registries": registries})
        self._isolated = info.get("isolation_verified") is True
        if not self._isolated:
            if "isolation_verified" not in info:
                self.isolation_error = (
                    f"MicroVM image {self.version} did not report command isolation. "
                    "Rebuild with the current Cipher runner and enable_runner_namespaces=true, "
                    "then select the new version in /sandbox or your shell."
                )
            elif info.get("isolation_failure") in ("network", "process", "workspace"):
                stage = info["isolation_failure"]
                self.isolation_error = f"MicroVM isolation failed during {stage} setup. " + {
                    "network": "Check the image's runner namespace permissions and iproute.",
                    "process": "Check PID and mount namespaces, Landlock ABI 2 or newer and libseccomp in the guest.",
                    "workspace": "Check the guest's scratch directories and package mirror.",
                }[stage]
            self.report("Guest commands disabled", self.isolation_error)
        elif not self._trusted_image:
            self.report("Manual guest approvals", "Pin the MicroVM image ARN and version in the launching shell.")
        self.report("Workspace ready", f"{self.vm_id} · {len(self.baseline)} files")
        if not self._closed:
            self._heartbeat_task = asyncio.create_task(self._heartbeat())

    async def _heartbeat(self) -> None:
        while not self._closed:
            await asyncio.sleep(_HEARTBEAT_SECONDS)
            with suppress(RemoteError):
                await self.active_workspace()

    async def prepare(self, name: str, arguments: dict[str, Any]) -> RemoteTool | PreparedTool:
        return await self.prepare_call(name, arguments, uuid4().hex)

    async def _commands_ready(self) -> None:
        await self.ensure_started()
        if not self._isolated:
            raise IsolationUnavailable(self.isolation_error)

    async def end_task(self, keep: set[str]) -> None:
        if self._closed or not self._isolated:
            return
        try:
            result = await self._send("/end_task", {"keep": sorted(keep)})
            if result.get("ended") is not True:
                raise RemoteError("The guest did not confirm task cleanup.")
        except (RemoteError, asyncio.CancelledError):
            # Do not let a process of uncertain ownership reach the next task.
            self.processes.keys.clear()
            await self.close()
            raise
        self.processes.keys.clear()

    async def ensure_started(self) -> None:
        if self._closed:
            raise RemoteError("This MicroVM session is closed.")
        if self._parent is not None:
            await self._parent.ensure_started()
            return
        if self._launch is None:
            self._launch = asyncio.create_task(self._start())
        launch = self._launch
        self._launch_waiters += 1
        try:
            await asyncio.shield(launch)
        except asyncio.CancelledError:
            # Withdraw an unanswered permission request when the last caller leaves.
            # Once AWS may have accepted a launch, retain its task for cleanup.
            if self._launch_waiters == 1 and not self._run_requested and not launch.done():
                launch.cancel()
                await asyncio.gather(launch, return_exceptions=True)
                if self._launch is launch:
                    self._launch = None
            raise
        except UploadDenied as error:
            if self.vm_id is not None:
                await self.close()
            elif self._launch is launch:
                self._launch = None
            raise RemoteError(str(error)) from None
        except Exception:
            await self.close()
            raise
        finally:
            self._launch_waiters -= 1

    async def prepare_call(self, name: str, arguments: dict[str, Any], tool_call_id: str) -> RemoteTool | PreparedTool:
        await self.ensure_started()
        if name in {"glob", "grep"} and not self._isolated:
            return prepare_search(name, arguments, self.snapshot_files)
        if name in PROCESS_TOOLS and not self._isolated:
            raise IsolationUnavailable(self.isolation_error)
        call_id = uuid4().hex
        response = await self._send("/prepare", {"call_id": call_id, "name": name, "arguments": arguments})
        approval = response.get("approval")
        if approval is not None and not isinstance(approval, str):
            raise RemoteError("The MicroVM runner returned an invalid approval preview.")
        if not approval and (
            name in {"delete", "write", "edit", "bash", "verify_http", "browser"}
            or name in {"service", "terminal"} and arguments.get("action") in {"start", "interact"}
        ):
            raise RemoteError("The MicroVM runner omitted a required approval preview.")
        share = name == "browser" and arguments.get("share_screenshot") is True
        if share:
            approval = "Send the guest screenshot to the configured vision model?\n" + (approval or "")
        eligible = self.automatic_ready and response.get("auto_eligible") is True and routine(name, arguments)
        return RemoteTool(self, call_id, approval, f"{name} · {tool_call_id} · {self.vm_id}", share, eligible)

    async def execute(self, call_id: str, label: str, *, share_screenshot: bool = False) -> str:
        if self._closed:
            raise RemoteError("This MicroVM session is closed.")
        seen_start = False
        try:
            try:
                await self._send("/execute", {"call_id": call_id})
            except RemoteConnectionError:
                pass
            except RemoteHTTPError as error:
                if error.status < 500:
                    raise
            deadline = monotonic() + _COMMAND_STATUS_SECONDS
            while not self._closed and monotonic() < deadline:
                try:
                    status = await self._send(f"/calls/{call_id}")
                except (RemoteHTTPError, RemoteConnectionError) as error:
                    if isinstance(error, RemoteHTTPError) and error.status not in (401, 403, 404, 502, 503, 504):
                        raise
                    await asyncio.sleep(1)
                    continue
                if not seen_start and status.get("started") is True:
                    self.report("Runner started", label)
                    seen_start = True
                if status.get("state") in ("completed", "failed"):
                    self._report_result(label, status)
                if status.get("state") == "completed":
                    if not isinstance(status.get("result"), str):
                        raise RemoteError("The MicroVM runner returned an invalid tool result.")
                    if share_screenshot and isinstance(status.get("screenshot"), str):
                        from .feedback.providers.browser import BrowserResult
                        return BrowserResult(status["result"], base64.b64decode(status["screenshot"], validate=True))
                    if "exit_code" not in status:
                        return status["result"]
                    code = status["exit_code"]
                    if code is not None and type(code) is not int:
                        raise RemoteError("The MicroVM runner returned an invalid exit status.")
                    fields = {"stdout": str, "stderr": str, "timed_out": bool,
                              "output_truncated": bool, "duration_ms": int}
                    if any(type(status.get(key)) is not kind for key, kind in fields.items()):
                        raise RemoteError("The MicroVM runner returned invalid command details.")
                    changes = status.get("changes", [])
                    if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
                        raise RemoteError("The MicroVM runner returned invalid file changes.")
                    return CommandResult(status["result"], _ProcessOutput(
                        status["stdout"], code, status["output_truncated"], status["timed_out"],
                        status["stderr"], status["duration_ms"],
                    ), changes)
                if status.get("state") == "failed":
                    error = status.get("error")
                    raise RemoteError(error if isinstance(error, str) else "The MicroVM tool failed.")
                await asyncio.sleep(0.2)
            self.report("Outcome unknown", label)
            raise RemoteError("Outcome unknown. Cipher could not verify the original tool call.")
        except asyncio.CancelledError:
            with suppress(RemoteError, TimeoutError):
                async with asyncio.timeout(3):
                    await self._send("/cancel", {"call_id": call_id})
            raise

    def _report_result(self, label: str, status: dict[str, Any]) -> None:
        lines = [label]
        if isinstance(status.get("exit_code"), int):
            lines.append(f'Exit code {status["exit_code"]}')
        if isinstance(status.get("duration_ms"), int):
            lines.append(f'Duration {status["duration_ms"]} ms')
        for field in ("stdout", "stderr", "error"):
            if isinstance(status.get(field), str) and status[field]:
                lines.append(f"{field}\n{status[field][:16000]}")
        if not any(status.get(field) for field in ("stdout", "stderr", "error")) and isinstance(status.get("result"), str):
            lines.append(status["result"][:16000])
        changes = status.get("changes")
        if isinstance(changes, list):
            for change in changes[:40]:
                if isinstance(change, dict):
                    lines.append(f'{change.get("status", "changed")} {change.get("path", "")}')
                    if isinstance(change.get("diff"), str):
                        lines.append(change["diff"][:2000])
        self.report("Runner failed" if status["state"] == "failed" else "Runner finished", "\n".join(lines))

    async def active_workspace(self) -> None:
        if self._parent is not None and not self._closed:
            await self._parent.active_workspace()
            return
        if self._closed or self._launch is None or self.vm_id is None:
            raise RemoteError("There is no active MicroVM workspace.")
        await asyncio.shield(self._launch)
        try:
            if (await self._send("/health")).get("ready") is not True:
                raise RemoteError("The MicroVM workspace is unavailable.")
        except RemoteError:
            if not self._closed:
                sandbox_status(self, "blocked")
            raise
        # Health can restore a previously verified guest, never establish isolation.
        if not self._closed and self._isolated:
            sandbox_status(self, "verified")

    async def snapshot_files(self) -> list[dict]:
        await self.ensure_started()
        files = (await self._send("/workspace")).get("files")
        if not isinstance(files, list) or len(files) > MAX_WORKSPACE_FILES:
            raise RemoteError("The MicroVM runner returned an invalid workspace snapshot.")
        # The guest can create its own memory files. Never apply them or adopt
        # them as the baseline for future reviews of ordinary project changes.
        files = [
            item for item in files
            if not (
                isinstance(item, dict) and isinstance(item.get("path"), str)
                and managed_memory(path_parts(item["path"]))
            )
        ]
        try:
            await asyncio.to_thread(decode_manifest, files)
        except WorkspaceError as error:
            raise RemoteError(str(error)) from error
        return files

    async def fork_workspace(self, *, readonly: bool = False) -> MicroVMTools:
        """Fork current guest files without launching another VM or reading the checkout."""
        await self.ensure_started()
        identifier = uuid4().hex
        child = MicroVMTools(self.root, self.region, self.image, self.version, activity=self.activity)
        child._parent, child._workspace_id = self, identifier
        child.vm_id, child.profile = self.vm_id, self.profile
        child._trusted_image = self._trusted_image
        child._readonly = readonly
        child.processes.root = self.processes.root.parent / f"cipher-agent-{identifier}" / "project"
        sandbox_status(child, "checking")
        create = asyncio.create_task(self._send("/fork", {"workspace_id": identifier, "readonly": readonly}))
        try:
            result = await asyncio.shield(create)
            if result.get("workspace_id") != identifier:
                raise RemoteError("The runner did not confirm the new workspace.")
            child._isolated = self._isolated and result.get("isolation_verified") is True
            if not self._closed:
                sandbox_status(child, "verified" if child._isolated else "blocked")
            child.original_upload = await child.snapshot_files()
            child.baseline = [dict(item) for item in child.original_upload]
            return child
        except BaseException as error:
            if isinstance(error, RemoteHTTPError) and error.status == 409 and str(error) == ISOLATION_REQUIRED:
                sandbox_status(child, "blocked")
            # A cancelled HTTP request can still create a workspace on the runner.
            with suppress(RemoteError):
                await create
            with suppress(RemoteError):
                await child.discard_workspace()
            raise

    async def merge_workspace(self, child: MicroVMTools) -> list[str]:
        if child._parent is not self or child._closed or self._closed:
            raise RemoteError("Expected an active child of this workspace.")
        response = await self._send("/merge", {"workspace_id": child._workspace_id})
        return self._changed_paths(response)

    async def import_workspace(self, sibling: MicroVMTools) -> list[str]:
        if (self._parent is None or sibling._parent is not self._parent or self is sibling
                or self._closed or sibling._closed or self._parent._closed):
            raise RemoteError("Only active siblings can share prerequisite changes.")
        response = await self._parent._send("/import", {
            "workspace_id": self._workspace_id, "source": sibling._workspace_id,
        })
        changes = self._changed_paths(response)
        self.original_upload = await self.snapshot_files()
        self.baseline = [dict(item) for item in self.original_upload]
        return changes

    @staticmethod
    def _changed_paths(response) -> list[str]:
        changes = response.get("changes")
        if not isinstance(changes, list) or not all(isinstance(path, str) for path in changes):
            raise RemoteError("Could not confirm the guest workspace merge.")
        return changes

    async def discard_workspace(self) -> None:
        if self._parent is None:
            raise RemoteError("The main workspace belongs to the MicroVM session.")
        if not self._closed:
            self._closed = True
            sandbox_status(self, "pending")
            self.processes.keys.clear()
            if not self._parent._closed:
                result = await self._parent._send("/discard", {"workspace_id": self._workspace_id})
                if result.get("discarded") is not True:
                    raise RemoteError("Could not confirm guest workspace cleanup.")

    async def review_patch(self) -> RemotePatch | None:
        if self._parent is not None:
            raise RemoteError("Only the main guest workspace can be applied locally.")
        await self.active_workspace()
        files = await self.snapshot_files()
        patch = await asyncio.to_thread(build_patch, self.baseline, files)
        return None if patch.empty else RemotePatch(self, patch, files)

    async def close(self) -> None:
        if self._parent is not None:
            await self.discard_workspace()
            return
        if self._closed:
            return
        self._closed = True
        sandbox_status(None, "pending")
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            await asyncio.gather(self._heartbeat_task, return_exceptions=True)
        if self._launch is not None and not self._launch.done() and self._launch is not asyncio.current_task():
            if not self._run_requested:
                self._launch.cancel()
            with suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(self._launch)
        if self.vm_id is not None:
            await self.processes.close()
            self.report("Sandbox termination requested", self.vm_id)
            await self._aws_call("terminate_microvm", microvmIdentifier=self.vm_id)
            if self.spending:
                self.spending.guest_stopped()
            if self.activity is not None:
                for _ in range(4):
                    try:
                        state = (await self._aws_call("get_microvm", microvmIdentifier=self.vm_id)).get("state")
                    except RemoteError:
                        break
                    if state == "TERMINATED":
                        self.report("Sandbox terminated", self.vm_id)
                        return
                    await asyncio.sleep(0.5)
