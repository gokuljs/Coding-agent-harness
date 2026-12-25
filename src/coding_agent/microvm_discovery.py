"""Find reusable Cipher images for review without launching guests or granting trust."""

import re

from .microvm_config import PROFILES, validate, validate_target


_BASE = "cipher-microvm"
_IMAGES = {f"{_BASE}-{name.removeprefix('cipher-')}": name for name in PROFILES if name != "cipher-base"}
_IMAGES[_BASE] = "cipher-base"


def _lookup(profile: str, region: str):
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError

    config = Config(connect_timeout=4, read_timeout=8, retries={"total_max_attempts": 1})
    try:
        session = boto3.Session(profile_name=profile or None, region_name=region)
        account = session.client("sts", config=config).get_caller_identity()["Account"]
        if not re.fullmatch("[0-9]{12}", account):
            raise ValueError
        client = session.client("lambda-microvms", config=config)
        items = []
        tokens = set()
        params = {"nameFilter": _BASE, "maxResults": 50}
        for _ in range(20):
            page = client.list_microvm_images(**params)
            if not isinstance(page["items"], list):
                raise ValueError
            items.extend(page["items"])
            token = page.get("nextToken")
            if token is None:
                return account, client.meta.partition, items
            if not isinstance(token, str) or not token or token in tokens:
                raise ValueError
            tokens.add(token)
            params["nextToken"] = token
    except ClientError as error:
        if (error.operation_name == "ListMicrovmImages"
                and error.response.get("Error", {}).get("Code") in {"AccessDenied", "AccessDeniedException"}):
            raise ValueError("AWS denied discovery. Check the profile and lambda:ListMicrovmImages permission.") from None
        raise ValueError("AWS lookup failed. Check your sign-in, profile and region, then retry.") from None
    except (KeyError, TypeError, ValueError):
        raise ValueError("Incomplete AWS response. Check your account and region, then retry.") from None
    except Exception:
        # Credential helpers and endpoint errors can include private configuration.
        raise ValueError("Cannot reach AWS. Check your sign-in, profile, region and connection.") from None
    raise ValueError("Too many AWS results. Narrow the search by entering an image ARN manually.")


def discover_deployment(profile: str, region: str, preferred: str) -> dict:
    """Only a successful, exhaustive lookup with no Cipher images returns data=None."""
    validate_target(profile, region)
    account, partition, items = _lookup(profile, region)
    pins = {}
    for item in items:
        if (not isinstance(item, dict) or not isinstance(item.get("name"), str)
                or not re.fullmatch("[a-zA-Z0-9_-]{1,64}", item["name"]) or not item.get("state")):
            raise ValueError("Invalid AWS image listing. Retry discovery.")
        name = item["name"]
        arn = f"arn:{partition}:lambda:{region}:{account}:microvm-image:{name}"
        if item.get("imageArn") != arn:
            raise ValueError("Unexpected image ARN. Check your AWS account and region.")
        key = _IMAGES.get(name)
        if key is None:
            continue
        if key in pins:
            raise ValueError("Conflicting Cipher image details. Check your AWS account and region.")
        version = item.get("latestActiveImageVersion")
        if item.get("state") not in ("CREATED", "UPDATED") or not version:
            raise ValueError(f"{name} is not ready. Check its build in AWS and retry.")
        pins[key] = {"image": arn, "version": version}

    if not pins:
        return {"account": account, "data": None}
    override = ""
    # A standalone image may predate named runner profiles.
    if set(pins) == {"cipher-base"}:
        pins = {"single": pins["cipher-base"]}
    elif preferred not in pins and "cipher-fullstack" not in pins and "cipher-base" in pins:
        override = "cipher-base"
    data = validate({"profile": profile, "region": region, "pins": pins, "override": override})
    return {"account": account, "data": data}
