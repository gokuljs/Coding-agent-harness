"""Mask credentials and split trace payloads into inspectable UTF-8 text."""

from __future__ import annotations

import json
import re
from typing import Any


PAYLOAD_PART_BYTES = 64 * 1024
_MASKED = "[redacted]"
_CREDENTIAL_NAME = (
    r"(?:authorization|password|passwd|passphrase|cookie|credentials?|"
    r"(?:api|private|signing|hmac)[._-]?key|(?:access|refresh|bearer|logfire)[._-]?token|"
    r"token|secret)"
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
    r"|AIza[A-Za-z0-9_-]{20,}|pylf_v\d+_[A-Za-z0-9_-]{12,})"
)


def payload_chunks(event: dict[str, Any], *, max_bytes: int = PAYLOAD_PART_BYTES) -> tuple[str, ...]:
    """Return ordered parts whose concatenation is the masked event data as JSON."""
    if max_bytes < 4:
        raise ValueError("A payload part must fit at least one UTF-8 character.")

    text = json.dumps(_mask(event["data"]), ensure_ascii=False, separators=(",", ":"))
    encoded = text.encode("utf-8", errors="backslashreplace")
    parts = []
    start = 0
    while start < len(encoded):
        end = min(len(encoded), start + max_bytes)
        while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
            end -= 1
        parts.append(encoded[start:end].decode("utf-8"))
        start = end
    return tuple(parts)


def _mask(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            _mask_text(key): _MASKED if _CREDENTIAL_KEY.search(key) else _mask(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask(item) for item in value]
    if isinstance(value, str):
        return _mask_text(value)
    return value


def _mask_text(value: str) -> str:
    # Tool arguments can be JSON strings. Scrub their fields without changing a
    # string's original formatting when it contains no credential values.
    if value.lstrip().startswith(("{", "[")):
        try:
            decoded = json.loads(value)
        except ValueError:
            pass
        else:
            masked = _mask(decoded)
            return value if masked == decoded else json.dumps(masked, ensure_ascii=False)
    value = _SECRET.sub(_MASKED, value)
    return _ASSIGNMENT.sub(lambda match: match["label"] + _MASKED, value)
