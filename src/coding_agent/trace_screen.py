"""Screen one complete turn, including the text exchanged with specialists."""

from __future__ import annotations

import json
import re
from itertools import pairwise
from typing import Any

from .trace_payloads import _CREDENTIAL_NAME, _MASKED, _SECRET, _structured_text


# Include values on the following line, quoted shell assignments, and CLI flags.
_LABEL = (
    rf"(?:{_CREDENTIAL_NAME}|(?:api|private|signing|hmac) key|"
    r"(?:client|consumer|app|webhook)[._ -]?secret|(?:db|database|user|admin)password)"
)
_FIELD = re.compile(rf"(?:^|[._-]){_LABEL}(?:$|[._-])", re.IGNORECASE)
_FLAG = re.compile(rf"--{_LABEL}", re.IGNORECASE)
_ASSIGNMENT = re.compile(
    rf"""(?P<label>(?<![a-z0-9]){_LABEL}["']?[ \t]*(?:[:=]|\bis\b)\s*|--{_LABEL}\s+)"""
    r"""(?P<value>\[redacted\]|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|"""
    # A failed command can return a line that ends inside a quoted value.
    r"""["'][^\r\n]*|(?:Bearer |Basic )?[^\s"',;}\]&]+)""",
    re.IGNORECASE,
)
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_URL_PASSWORD = re.compile(r"(?P<label>://[^\s/:@]*:)(?P<value>[^@/\s]+)(?=@)")
_COOKIE = re.compile(r"(?P<label>\bCookie:[ \t]*)(?P<value>[^\r\n]+)", re.IGNORECASE)
_JWT = re.compile(r"\beyJ[\w-]{6,}\.[\w-]{6,}\.[\w-]{6,}")


def _message_text(value: Any):
    """Walk neighboring text segments without treating roles or IDs as message text."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _message_text(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in {"content", "text", "result", "prompt", "answer"} or isinstance(item, (list, dict)):
                yield from _message_text(item)


def screen_transcript(data: Any, *, credentials: set[str] | None = None) -> Any:
    """Return a screened JSON copy. On failure, the caller must omit the transcript."""
    secrets: set[str] = set()

    def hide(value: str) -> str:
        if value and value != _MASKED:
            secrets.add(value)
            if value.lower().startswith(("basic ", "bearer ")):
                secrets.add(value.partition(" ")[2].strip())
            # Bound the work of checking arbitrarily large tool output for echoes.
            if len(secrets) > 256:
                raise ValueError("Too many distinct credentials to screen efficiently")
        return _MASKED

    def assignment(match: re.Match[str]) -> str:
        value = match["value"]
        if match.re is _COOKIE:
            for pair in value.split(";"):
                hide(pair.partition("=")[2].strip())
        elif match.re is _ASSIGNMENT and value.endswith((".", "!", "?", ")")):
            # An earlier copy can omit the punctuation that ends this sentence.
            hide(value.rstrip(".!?)"))
        return match["label"] + hide(value.strip("\"'"))

    def screen(text: str) -> str:
        # Tool calls can encode their arguments in JSON inside a string.
        parsed = _structured_text(text)
        if not isinstance(parsed, str):
            masked = visit(parsed)
            return text if masked == parsed else json.dumps(masked, ensure_ascii=False)
        text = _PRIVATE_KEY.sub(lambda match: hide(match[0]), text)
        text = _SECRET.sub(lambda match: hide(match[0]), text)
        text = _JWT.sub(lambda match: hide(match[0]), text)
        text = _URL_PASSWORD.sub(assignment, text)
        text = _COOKIE.sub(assignment, text)
        return _ASSIGNMENT.sub(assignment, text)

    def visit(value: Any, sensitive: bool = False) -> Any:
        if isinstance(value, dict):
            return {screen(key): visit(item, sensitive or bool(_FIELD.search(key)))
                    for key, item in value.items()}
        if isinstance(value, list):
            result = []
            after_flag = False
            for item in value:
                result.append(visit(item, sensitive or after_flag))
                after_flag = isinstance(item, str) and bool(_FLAG.fullmatch(item))
            return result
        if isinstance(value, str):
            return hide(value) if sensitive else screen(value)
        if value is None or isinstance(value, bool):
            return _MASKED if sensitive else value
        if isinstance(value, (int, float)):
            return hide(str(value)) if sensitive else value
        raise TypeError("Expected a JSON transcript")

    # A paste or a runner can split a credential across adjacent text parts.
    # Check only the boundaries, before any per-message masking or chunking.
    for value in credentials or ():
        hide(value)
    for left, right in pairwise(_message_text(data)):
        if left.rstrip().endswith((":", "=")):
            tail = left[-128:] + "\n" + right
            for found in _ASSIGNMENT.finditer(tail):
                if found.start("value") > min(128, len(left)):
                    assignment(found)
        for value in credentials or ():
            n = len(value) - 1
            if n <= 0:
                continue
            prefix = left[-n:]
            start = (prefix + right[:n]).find(value)
            if start >= 0:
                split = len(prefix) - start
                hide(value[:split])
                hide(value[split:])

    masked = visit(data)
    if not secrets:
        return masked

    # A later draft can identify a credential copied verbatim earlier in the turn.
    # Use literal replacement: compiled regular expressions would cache credentials.
    echoes = sorted((secret for secret in secrets if len(secret) >= 4), key=len, reverse=True)
    short = secrets.difference(echoes)

    def remove_echoes(value: Any) -> Any:
        if isinstance(value, dict):
            # Keys were screened for credentials above. Literal replacement here
            # could rename fields like "calls" and invalidate the transcript.
            return {key: remove_echoes(item) for key, item in value.items()}
        if isinstance(value, list):
            return [remove_echoes(item) for item in value]
        if isinstance(value, str):
            for secret in echoes:
                value = value.replace(secret, _MASKED)
            if short:
                value = re.sub(r"\b\w{1,3}\b", lambda m: _MASKED if m[0] in short else m[0], value)
        return value

    return remove_echoes(masked)
