"""Keep the shape of private interactions for offline replay, never their payloads."""

from typing import Any

PRIVATE = "[private context]"


def _message(message: dict[str, Any]) -> dict[str, Any]:
    parts = []
    for part in message["parts"]:
        kind = part["part_kind"]
        if kind == "tool-call":
            # Preserve malformed JSON so replay still exercises the failed tool path.
            args = part["args"]
            if isinstance(args, str):
                import json

                try:
                    args = json.loads(args)
                except ValueError:
                    args = []
            parts.append({
                "part_kind": kind, "tool_name": part["tool_name"],
                "tool_call_id": part["tool_call_id"], "args": {} if isinstance(args, dict) or args is None else "[",
            })
        elif kind == "tool-return":
            parts.append({
                "part_kind": kind, "tool_name": part["tool_name"],
                "tool_call_id": part["tool_call_id"], "outcome": part["outcome"], "content": PRIVATE,
            })
        elif kind in ("system-prompt", "user-prompt", "text"):
            content = part["content"]
            parts.append({"part_kind": kind, "content": "" if not str(content).strip() else PRIVATE})
    return {"kind": message["kind"], "parts": parts}


def private_event(kind: str, data: dict[str, Any]) -> dict[str, Any]:
    result = {**data, "private": True}
    if kind == "model_request":
        result["messages"] = [_message(message) for message in data["messages"]]
    elif kind == "model_response":
        result["response"] = _message(data["response"])
    elif kind in ("input", "output"):
        key = "message" if kind == "input" else "event"
        event = dict(data[key])
        # A delegated task ID is free text supplied by the model.
        for field in ("details", "message", "text", "task_id"):
            if event.get(field):
                event[field] = PRIVATE
        result[key] = event
    else:
        for key in ("approval", "content", "result", "message"):
            if data.get(key) is not None:
                result[key] = PRIVATE
        if "arguments" in data:
            result["arguments"] = {}
    return result
