"""Local sandbox preferences and deployment review, separate from the chat worker."""

import json
import sys
from pathlib import Path

from .microvm import MicroVMTools
from .microvm_access import UploadAccess
from .microvm_config import approved, configure, describe
from .microvm_deploy import Deployment
from .sessions import project_workspace
from .settings import save_preferences
from .worktrees import identity


class Sandbox:
    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve(strict=True)
        self.project = project_workspace(self.workspace)
        self.identities = identity(self.workspace), identity(self.project)
        self.deployment = None

    def _access(self):
        tools = MicroVMTools.configured(self.workspace, {})
        tools.original_workspace = self.project
        return tools.upload_access()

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
                access = self._access()
                info.update(destination=access.destination, allowed=access.allowed)
            except ValueError as error:
                info["notice"] = str(error)
            except OSError:
                info["notice"] = "Cannot read upload permissions. Check private settings and project access."
        return info

    def handle(self, request):
        if self.identities != (identity(self.workspace), identity(self.project)):
            raise ValueError("The project changed. Reopen /sandbox.")
        action = request["action"]
        if action == "status":
            return self._status()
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
            candidate = Deployment(self.workspace, profile=request["profile"], region=request["region"],
                                   namespaces=request["namespaces"], role=request["role"],
                                   toolchain=request["toolchain"])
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
