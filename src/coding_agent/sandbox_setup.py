"""Local sandbox preferences and deployment review, separate from the chat worker."""

import json
import sys
from pathlib import Path

from .microvm import MicroVMTools
from .microvm_access import UploadAccess
from .microvm_config import approved, configure, describe
from .microvm_deploy import Deployment
from .microvm_discovery import discover_deployment
from .sessions import project_workspace
from .settings import config_dir, save_preferences
from .worktrees import identity


class Sandbox:
    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve(strict=True)
        self.project = project_workspace(self.workspace)
        self.identities = identity(self.workspace), identity(self.project)
        self.deployment = None
        self.empty_target = None

    def _access(self):
        tools = MicroVMTools.configured(self.workspace, {})
        tools.original_workspace = self.project
        return tools.upload_access()

    def _managed_account(self, info):
        if info["source"] != "Saved":
            return None
        accounts = {pin["image"].split(":")[4] for pin in info["pins"].values()}
        if len(accounts) == 1:
            account = accounts.pop()
            folder = config_dir(self.workspace) / f"terraform-{account}-{info['region']}"
            if not folder.is_symlink() and (folder / "terraform.tfstate").is_file():
                return account
        return None

    def _status(self):
        try:
            info = describe(self.workspace)
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError, OSError):
            # Neither switching to Local nor revoking a previous grant needs a working image.
            return {"source": "Unavailable", "project": str(self.project), "destination": "",
                    "allowed": False, "profile": "", "region": "", "pins": {}, "override": "",
                    "preferred": "cipher-base",
                    "notice": "Check CIPHER_MICROVM_* in your shell and your saved AWS settings, then refresh."}
        info.update(project=str(self.project), allowed=False, destination="")
        if info["source"] in {"Shell", "Saved"}:
            try:
                info["managed"] = bool(self._managed_account(info))
                access = self._access()
                info.update(destination=access.destination, allowed=access.allowed)
            except ValueError as error:
                info["notice"] = str(error)
            except OSError:
                info["notice"] = "Cannot read upload permissions. Check private settings and project access."
        return info

    def _discover(self, profile, region):
        self.empty_target = None
        self.deployment = None
        state = self._status()
        if state["source"] in {"Shell", "Unavailable"}:
            return state
        state.pop("notice", None)
        state.update(profile=profile, region=region, override="", pins={}, destination="", allowed=False, managed=False)
        try:
            result = discover_deployment(profile, region, state["preferred"])
        except ValueError as error:
            return {**state, "source": "Lookup failed", "notice": str(error)}
        state["account"] = result["account"]
        if result["data"] is not None:
            return {**state, **result["data"], "source": "Discovered"}
        self.empty_target = (profile, region, result["account"])
        return {**state, "source": "No images"}

    def handle(self, request):
        if request["action"] in ("local", "allow", "revoke", "save", "plan", "apply"):
            from .session_store import lifecycle
            with lifecycle(profile=True, workspace=self.workspace):
                return self._handle(request)
        return self._handle(request)

    def _handle(self, request):
        if self.identities != (identity(self.workspace), identity(self.project)):
            raise ValueError("The project changed. Reopen /sandbox.")
        action = request["action"]
        if action == "status":
            return self._status()
        if action == "discover":
            return self._discover(request["profile"], request["region"])
        if action == "local":
            save_preferences(execution="local", workspace=self.workspace)
            return {"mode": "local"}
        if action == "revoke":
            UploadAccess(self.project, self.workspace, "").set_allowed(False)
            return self._status()
        if action == "allow":
            access = self._access()
            if access.destination != request["destination"]:
                raise ValueError("The AWS destination changed. Refresh before allowing uploads.")
            access.set_allowed(True)
            return self._status()
        if action == "save":
            source, deployment = approved(self.workspace)
            if source == "Shell":
                if deployment != request["data"]:
                    raise ValueError("Shell settings take precedence. Change the image in your launching shell.")
                self._access()
                save_preferences(execution="microvm", workspace=self.workspace)
            else:
                configure(self.workspace, request["data"])
            return {"mode": "microvm"}
        if action == "plan":
            self.deployment = None
            profile, region = request["profile"], request["region"]
            current = self._status()
            updating = (profile, region) == (current["profile"], current["region"]) and current.get("managed")
            if updating:
                account = self._managed_account(current)
            else:
                if not self.empty_target or self.empty_target[:2] != (profile, region):
                    raise ValueError("Check this AWS profile and region for an existing sandbox first.")
                account = self.empty_target[2]
                # An image may have finished building while the setup form was open.
                checked = self._discover(profile, region)
                if checked["source"] != "No images" or checked["account"] != account:
                    return checked
            candidate = Deployment(self.workspace, profile=profile, region=region,
                                   namespaces=request["namespaces"], role=request["role"],
                                   toolchain=request["toolchain"])
            if candidate.account != account:
                raise ValueError("The AWS account changed. Check for existing sandboxes again.")
            plan = candidate.plan()
            self.deployment = candidate
            return plan
        if action == "cancel":
            self.deployment = None
            return {}
        if action == "apply" and self.deployment is not None:
            candidate, self.deployment = self.deployment, None
            return {"data": candidate.apply(request["token"])}
        raise ValueError("Unknown action or expired review. Open /sandbox and try again.")


def serve(workspace, reader, writer):
    control = None
    for line in reader:
        try:
            if len(line) > 65536:
                raise ValueError("Sandbox request is too large.")
            control = control or Sandbox(workspace)
            response = control.handle(json.loads(line))
        except (TypeError, KeyError, AttributeError, json.JSONDecodeError, RecursionError):
            response = {"error": "Cannot read sandbox configuration. Check your image settings."}
        except ValueError as error:
            response = {"error": str(error)}
        except OSError:
            response = {"error": "Cannot access sandbox settings. Check project access and private permissions."}
        print(json.dumps(response), file=writer, flush=True)


if __name__ == "__main__":
    serve(Path(sys.argv[1]), sys.stdin, sys.stdout)
