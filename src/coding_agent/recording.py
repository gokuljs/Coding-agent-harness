"""Store Cipher events in private, ordered AgentTape cassettes."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from time import time_ns
from typing import Any, TextIO
from uuid import uuid4

from agenttape import Cassette, Interaction
from agenttape.errors import AgentTapeError
from pydantic import TypeAdapter
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ModelResponse
from pydantic_ai.tools import ToolDefinition


_FORMAT = "cipher-session-v1"
_TOOL_DEFINITIONS = TypeAdapter(list[ToolDefinition])


def serialize_model_request(
    messages: list[ModelMessage], tools: list[ToolDefinition]
) -> dict[str, Any]:
    return {
        "messages": ModelMessagesTypeAdapter.dump_python(messages, mode="json"),
        "tools": _TOOL_DEFINITIONS.dump_python(tools, mode="json"),
    }


def serialize_model_response(response: ModelResponse) -> dict[str, Any]:
    return ModelMessagesTypeAdapter.dump_python([response], mode="json")[0]


def recording_directory(settings: Mapping[str, str]) -> Path:
    if directory := settings.get("CIPHER_RECORDINGS_DIR"):
        return Path(directory).expanduser()
    state = Path(settings.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "cipher" / "recordings"


class Recording:
    def __init__(
        self, directory: Path, warn: Callable[[str], None], session_id: str | None = None
    ) -> None:
        self.session_id = session_id or uuid4().hex
        self.path = directory / f"{self.session_id}.json"
        self._partial = self.path.with_suffix(".partial")
        self._warn = warn
        self._stream: TextIO | None = None
        self._count = 0
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self._partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            self._stream = os.fdopen(fd, "w", encoding="utf-8")
            header = Cassette(
                run_id=self.session_id,
                created_at=datetime.now(UTC).isoformat(),
                meta={"format": _FORMAT},
            ).to_dict()
            del header["interactions"]
            # Append interactions as they occur and publish the cassette only once complete.
            self._stream.write(json.dumps(header)[:-1] + ', "interactions": [\n')
            self._stream.flush()
        except (OSError, ValueError):
            self._failed()

    def observe(self, kind: str, data: dict[str, Any]) -> None:
        self.record({"sequence": self._count + 1, "kind": kind, "time_ns": time_ns(), "data": data})

    def record(self, event: dict[str, Any]) -> None:
        if self._stream is None:
            return
        try:
            kind = event["kind"]
            interaction = Interaction(
                index=self._count,
                kind="llm" if kind.startswith("model_") else "tool",
                boundary=f"cipher.{kind}",
                request=event["data"],
                metadata={"time_ns": event["time_ns"], "sequence": event["sequence"]},
            )
            separator = ",\n" if self._count else ""
            self._stream.write(separator + json.dumps(interaction.to_dict(), ensure_ascii=True))
            self._stream.flush()
            self._count += 1
        except (OSError, TypeError, ValueError):
            self._failed()

    def close(self) -> None:
        if self._stream is None:
            return
        try:
            self._stream.write("\n]}\n")
            self._stream.close()
            self._partial.rename(self.path)
            self._stream = None
        except (OSError, ValueError):
            self._failed()

    def _failed(self) -> None:
        if self._stream is not None:
            with suppress(OSError):
                self._stream.close()
            self._stream = None
        self._warn("The local session recording could not be written. You can keep using Cipher.")


def load_recording(path: Path) -> tuple[str, list[dict[str, Any]]]:
    if path.suffix == ".partial":
        raise ValueError("The session recording is incomplete.")
    try:
        cassette = Cassette.from_dict(json.loads(path.read_text(encoding="utf-8")))
        if cassette.meta.get("format") != _FORMAT or not cassette.run_id:
            raise ValueError("Unsupported Cipher recording format.")
        events = []
        for index, item in enumerate(cassette.interactions, 1):
            if (
                item.index != index - 1
                or not item.boundary
                or not item.boundary.startswith("cipher.")
                or item.metadata.get("sequence") != index
                or not isinstance(item.metadata.get("time_ns"), int)
                or not isinstance(item.request, dict)
            ):
                raise ValueError(f"Invalid recording event at step {index}.")
            events.append({
                "sequence": index,
                "kind": item.boundary.removeprefix("cipher."),
                "time_ns": item.metadata["time_ns"],
                "data": item.request,
            })
    except (AgentTapeError, AttributeError, TypeError, KeyError, json.JSONDecodeError) as error:
        raise ValueError("Invalid Cipher recording.") from error
    return cassette.run_id, events
