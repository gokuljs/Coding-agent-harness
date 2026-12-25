"""Select reviewed AWS image versions. Discovery alone never grants trust."""

import configparser
import json
import os
import re
import stat
from pathlib import Path

from .feedback.discovery import discover
from .settings import CHECKOUT, read_profile, save_profile

STATE = CHECKOUT / "infra/microvm/terraform.tfstate"
PROFILES = {"cipher-base", "cipher-python", "cipher-web", "cipher-go", "cipher-rust", "cipher-fullstack"}


def preferred(root: Path) -> str:
    languages = {"web" if p.language in {"javascript", "typescript"} else p.language for p in discover(root)}
    return "cipher-" + (next(iter(languages), "base") if len(languages) <= 1 else "fullstack")


def selected(root: Path, deployment: dict) -> str:
    pins = deployment["pins"]
    if not deployment.get("override"):
        if "single" in pins:
            return "single"
        name = preferred(root)
        if name not in pins and "cipher-fullstack" in pins:
            return "cipher-fullstack"
    else:
        name = deployment["override"]
    if name not in pins:
        raise ValueError(f"No approved MicroVM profile for {name}. Pick an available image in /sandbox.")
    return name


def validate_target(profile: str, region: str):
    if not isinstance(profile, str) or not re.fullmatch(r"[\w.@+=,-]{0,128}", profile, re.ASCII):
        raise ValueError("Enter an AWS profile name or leave it blank for the default credentials.")
    if not isinstance(region, str) or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]+", region):
        raise ValueError("Enter an AWS region such as us-east-1.")


def validate(data: dict):
    profile, region = data.get("profile", ""), data.get("region")
    validate_target(profile, region)
    pins, override = data.get("pins"), data.get("override", "")
    if (not isinstance(override, str) or not isinstance(pins, dict) or not pins
            or (set(pins) != {"single"} and not set(pins) <= PROFILES)):
        raise ValueError("Expected approved MicroVM profiles or a single image.")
    clean = {}
    for name, item in pins.items():
        if not isinstance(item, dict):
            raise ValueError("Expected an image ARN and pinned version.")
        image, version = item.get("image"), item.get("version")
        if not isinstance(image, str) or not re.fullmatch(
            rf"arn:aws(?:-[a-z-]+)?:lambda:{re.escape(region)}:[0-9]+:microvm-image:[A-Za-z0-9_-]+", image
        ):
            raise ValueError("Enter a MicroVM image ARN that matches the AWS region.")
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
            raise ValueError("Pin a numeric image version.")
        clean[name] = {"image": image, "version": version}
    return {"profile": profile, "region": region, "pins": clean, "override": override}


def from_outputs(outputs: dict, profile: str = "") -> dict:
    """Read only the reviewed deployment fields from Terraform output -json."""
    try:
        if "microvm_profiles" in outputs:
            pins = outputs["microvm_profiles"]["value"]
        else:
            pins = {"single": {"image": outputs["microvm_image_arn"]["value"],
                               "version": outputs["microvm_image_version"]["value"]}}
        return validate({"profile": profile, "region": outputs["aws_region"]["value"], "pins": pins})
    except (KeyError, TypeError) as error:
        raise ValueError("Missing MicroVM deployment outputs.") from error


def _aws_defaults():
    profile = os.getenv("AWS_PROFILE", os.getenv("AWS_DEFAULT_PROFILE", ""))
    region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
    if not region:
        config = configparser.RawConfigParser()
        try:
            config.read(os.getenv("AWS_CONFIG_FILE", Path.home() / ".aws/config"))
            section = f"profile {profile}" if profile and profile != "default" else "default"
            region = config.get(section, "region", fallback="")
        except (configparser.Error, OSError, UnicodeError):
            region = ""
    return profile, region


def _suggestion(profile: str):
    # Never run Terraform or load its providers for discovery.
    try:
        fd = os.open(STATE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_size < 8 * 1024 * 1024:
                return from_outputs(json.load(stream)["outputs"], profile)
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


def approved(root: Path) -> tuple[str, dict | None]:
    """Shell pins take precedence. Do not mix an incomplete shell pin with saved fields."""
    env = os.environ
    profile = env.get("AWS_PROFILE", env.get("AWS_DEFAULT_PROFILE", ""))
    override = env.get("CIPHER_MICROVM_PROFILE", "")
    if "CIPHER_MICROVM_PROFILES" in env:
        pins = json.loads(env["CIPHER_MICROVM_PROFILES"])
    elif "CIPHER_MICROVM_IMAGE_ARN" in env or "CIPHER_MICROVM_IMAGE_VERSION" in env:
        pins = {"single": {"image": env.get("CIPHER_MICROVM_IMAGE_ARN"),
                           "version": env.get("CIPHER_MICROVM_IMAGE_VERSION")}}
    else:
        private = read_profile(root).get("aws_deployment")
        if private:
            return "Saved", validate({**private, "profile": profile or private["profile"],
                                      "override": override or private["override"]})
        if override:
            raise ValueError("Set CIPHER_MICROVM_PROFILES to the approved image versions.")
        return "Unconfigured", None
    if not isinstance(pins, dict) or not pins:
        raise ValueError("Expected a map of approved MicroVM profiles.")
    pin = next(iter(pins.values()))
    image = pin.get("image") if isinstance(pin, dict) else None
    parts = image.split(":", 5) if isinstance(image, str) else []
    region = env.get("CIPHER_MICROVM_REGION") or (parts[3] if len(parts) == 6 else "")
    return "Shell", validate({"region": region, "profile": profile, "pins": pins, "override": override})


def describe(root: Path) -> dict:
    source, data = approved(root)
    if data is None:
        profile, region = _aws_defaults()
        data = _suggestion(profile)
        if data:
            source = "Terraform suggestion"
        else:
            data = {"profile": profile, "region": region, "pins": {}, "override": ""}
    return {**data, "source": source, "preferred": preferred(root)}


def configure(root: Path, data: dict):
    deployment = validate(data)
    selected(root, deployment)
    save_profile({"execution": "microvm", "aws_deployment": deployment}, workspace=root)
