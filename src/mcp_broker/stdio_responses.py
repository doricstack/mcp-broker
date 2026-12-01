"""Read what a stdio upstream sent back."""

from __future__ import annotations

from typing import Any


def response_is_not_initialized(response: dict[str, Any]) -> bool:
    error = response.get("error")
    if not isinstance(error, dict):
        return False
    if (
        error.get("code") == -32602
        and error.get("message") == "Invalid request parameters"
        and error.get("data") == ""
    ):
        return True
    message = error.get("message")
    if error.get("code") == -32002:
        return True
    if not isinstance(message, str):
        return False
    lowered = message.lower()
    return "not initialized" in lowered or "before initialization was complete" in lowered


def is_jsonrpc_notification(message: dict[str, Any]) -> bool:
    return "id" not in message and isinstance(message.get("method"), str)


def response_identity(message: dict[str, Any]) -> str:
    parts = [f"id={message.get('id')!r}"]
    method = message.get("method")
    if isinstance(method, str):
        parts.append(f"method={method!r}")
    return ", ".join(parts)


def format_response_error(error: dict[str, Any]) -> str:
    parts: list[str] = []
    code = error.get("code")
    if code is not None:
        parts.append(str(code))
    message = error.get("message")
    if message is not None:
        parts.append(str(message))
    data = error.get("data")
    if data is not None:
        parts.append(f"data={data!r}")
    if not parts:
        return repr(error)
    return " ".join(parts)
