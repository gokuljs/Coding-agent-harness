"""Review and apply an exact local Terraform plan for the Cipher runner."""

import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .microvm_config import PROFILES, from_outputs, validate_target
from .settings import CHECKOUT, config_dir

_MODULE = ("main.tf", "outputs.tf", "variables.tf", "versions.tf", ".terraform.lock.hcl")


class ProvisionError(ValueError):
    """A safe diagnostic for the terminal. Never forward raw AWS or Terraform stderr."""


def _account(profile, region):
    import boto3
    from botocore.config import Config

    try:
        session = boto3.Session(profile_name=profile or None, region_name=region)
        sts = session.client("sts", config=Config(connect_timeout=5, read_timeout=8, retries={"total_max_attempts": 2}))
        account = sts.get_caller_identity()["Account"]
        if re.fullmatch(r"[0-9]{12}", account):
            return account
    except Exception:
        pass
    raise ProvisionError("Cannot confirm the AWS account. Check your profile, sign-in and region.")


class Deployment:
    """Keep review authority in memory. Each apply attempt consumes that authority."""

    def __init__(self, workspace: Path, *, profile: str, region: str, toolchain: str,
                 namespaces: bool = False, role: str = ""):
        validate_target(profile, region)
        if toolchain not in PROFILES or not isinstance(namespaces, bool):
            raise ProvisionError("Choose a supported runner and guest permissions.")
        if not re.fullmatch(r"[A-Za-z0-9_+=,.@-]{0,64}", role):
            raise ProvisionError("Enter an existing IAM role name or leave it blank.")
        self.profile, self.region, self.role = profile, region, role
        self.toolchain, self.namespaces = toolchain, namespaces
        self.account = _account(profile, region)
        self.folder = config_dir(workspace) / f"terraform-{self.account}-{region}"
        self.folder.mkdir(mode=0o700, exist_ok=True)
        info = self.folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ProvisionError("Keep Terraform state in a private directory.")
        self._token = None
        self._files = {}

    @contextmanager
    def _lock(self):
        fd = os.open(self.folder, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ProvisionError("Another session is updating this deployment. Try again after it finishes.")
            if any(p.is_symlink() for p in self.folder.iterdir()):
                raise ProvisionError("Terraform files cannot be symlinks.")
            yield
        finally:
            os.close(fd)

    def _run(self, *args):
        # Keep provider credentials local and never inherit TF_CLI_ARGS, TF_VAR_* or a foreign state directory.
        env = {key: value for key, value in os.environ.items()
               if key in ("HOME", "PATH", "TMPDIR", "LANG", "HTTPS_PROXY", "NO_PROXY") or key.startswith("AWS_")}
        if self.profile:
            for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_DEFAULT_PROFILE"):
                env.pop(key, None)
            env["AWS_PROFILE"] = self.profile
        env.update(AWS_REGION=self.region, AWS_DEFAULT_REGION=self.region, TF_IN_AUTOMATION="1", TF_INPUT="0")
        step = args[1] if args[0] == "terraform" else "runner build"
        try:
            process = subprocess.run(list(args), cwd=self.folder, env=env, stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, timeout=3600 if step == "apply" else 300)
        except FileNotFoundError:
            raise ProvisionError("Install Terraform 1.11 or later and retry.") from None
        except subprocess.TimeoutExpired:
            raise ProvisionError(f"Timed out during {step}. Check deployment state before creating another plan.") from None
        if process.returncode:
            raise ProvisionError(f"Terraform {step} failed. Check the AWS permissions and state in {self.folder}. "
                                 "Review a fresh plan before retrying.")
        return process.stdout

    def _fingerprints(self):
        return {path.name: hashlib.sha256(path.read_bytes()).digest() for path in self.folder.iterdir()
                if path.is_file()}

    def plan(self) -> dict:
        self._token = None
        with self._lock():
            for name in _MODULE:
                (self.folder / name).write_bytes((CHECKOUT / "infra/microvm" / name).read_bytes())
            # Bind Terraform's own credential resolution to the account shown in the review.
            (self.folder / "override.tf").write_text(
                f'provider "aws" {{\n  allowed_account_ids = ["{self.account}"]\n}}\n'
            )
            # Retain previously built profiles in this deployment when adding a toolchain.
            profiles = {"cipher-base", self.toolchain}
            profiles.update(name for name in PROFILES if (self.folder / f"{name}.zip").exists())
            artifacts = {}
            for name in sorted(profiles):
                artifact = str(self.folder / f"{name}.zip")
                self._run(sys.executable, "-I", str(CHECKOUT / "sandbox/package.py"), artifact, "--profile", name)
                artifacts[name] = artifact
            variables = {"artifact_zip": artifacts.pop("cipher-base"), "profile_artifacts": artifacts,
                         "aws_region": self.region, "operator_role_name": self.role or None,
                         "enable_runner_namespaces": self.namespaces}
            (self.folder / "cipher.auto.tfvars.json").write_text(json.dumps(variables))
            self._run("terraform", "init", "-input=false", "-no-color", "-lockfile=readonly")
            self._run("terraform", "plan", "-input=false", "-no-color", "-out=cipher.plan")
            files = self._fingerprints()
            text = self._run("terraform", "show", "-no-color", "cipher.plan")
            if not text.strip() or len(text.encode()) > 500_000 or files != self._fingerprints():
                raise ProvisionError("Cannot display the full unchanged plan. Review it manually in Terraform.")
            self._token = uuid4().hex
            self._files = files
            heading = (f"AWS account {self.account} · {self.region} · {self.profile or 'default credentials'}\n"
                       f"Local state: {self.folder}\n"
                       "S3 storage, image builds, logs and running guests may incur charges.\n")
            return {"token": self._token, "text": heading + text}

    def apply(self, token: str) -> dict:
        expected, self._token = self._token, None
        if not expected or token != expected:
            raise ProvisionError("Review and approve a fresh plan before applying.")
        with self._lock():
            if _account(self.profile, self.region) != self.account or self._files != self._fingerprints():
                raise ProvisionError("The deployment changed. Review a fresh plan.")
            self._run("terraform", "apply", "-input=false", "-no-color", "cipher.plan")
            data = from_outputs(json.loads(self._run("terraform", "output", "-json")), self.profile)
            if data["region"] != self.region or any(
                pin["image"].split(":")[4] != self.account for pin in data["pins"].values()
            ):
                raise ProvisionError("Unexpected AWS account or region in the deployment outputs.")
            return data
