"""Mask credentials in local output, session history, and model data."""

import json
import re
from typing import Any

_MASKED = "[redacted]"
_CREDENTIAL_NAME = (
    r"(?:authorization|password|passwd|passphrase|cookie|credentials?|"
    r"(?:api|private|signing|hmac)[._-]?key|(?:[a-z]+[._-]?)?token|secret)"
)
_CREDENTIAL_KEY = re.compile(rf"(?:^|[._-]){_CREDENTIAL_NAME}(?:$|[._-])", re.IGNORECASE)
_ASSIGNMENT = re.compile(
    rf"(?P<label>(?<![A-Za-z0-9]){_CREDENTIAL_NAME}[\"']?[ \t]*[:=][ \t]*)"
    r"(?:\[redacted\]|(?:Bearer|Basic)[ \t]+[^\s\"',;}\]]+"
    r"|\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\s\"',;}\]]+)",
    re.IGNORECASE,
)
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|(?i:\b(?:Bearer|Basic))[ \t]+[A-Za-z0-9._~+/=-]{8,}"
    r"|\b(?:sk-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|wk-[A-Za-z0-9_-]+\.ws-[A-Za-z0-9_-]+"
    r"|AIza[A-Za-z0-9_-]{20,}|pylf_v\d+_[A-Za-z0-9_-]{12,})"
)


def contains_credentials(value: Any) -> bool:
    """Check whether the session needs private recording."""
    return mask(value) != value


def mask(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            mask_text(key): _MASKED if _CREDENTIAL_KEY.search(key) else mask(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [mask(item) for item in value]
    if isinstance(value, str):
        return mask_text(value)
    return value


def mask_text(value: str) -> str:
    # Tool arguments can be JSON strings. Scrub their fields without changing a
    # string's original formatting when it contains no credential values.
    decoded = _structured_text(value)
    if not isinstance(decoded, str):
        masked = mask(decoded)
        return value if masked == decoded else json.dumps(masked, ensure_ascii=False)
    value = _SECRET.sub(_MASKED, value)
    return _ASSIGNMENT.sub(lambda match: match["label"] + _MASKED, value)


def _structured_text(value: str) -> Any:
    if value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value
