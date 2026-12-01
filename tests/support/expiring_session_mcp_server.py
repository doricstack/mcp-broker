"""A real stdio MCP server whose session has expired until a sign-in finishes.

Run as an upstream: `python expiring_session_mcp_server.py <directory>`. Every
tool answers with an auth error until the `sign_in` tool has been called. The
sign-in writes `sign_in.reached` when it starts and finishes when the test
creates `sign_in.release`, so a test can look at the broker mid-repair.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

SIGN_IN_TOOL = "sign_in"
EXPIRED_TEXT = "Error: session expired"
SIGNED_IN_TEXT = "signed in"
ANSWER_TEXT = "notes"
# A test that dies without releasing the sign-in must not leave the server behind.
HELD_AT_MOST_SECONDS = 30.0


def reached(directory: Path) -> Path:
    return directory / f"{SIGN_IN_TOOL}.reached"


def release(directory: Path) -> Path:
    return directory / f"{SIGN_IN_TOOL}.release"


def _text(text: str, *, is_error: bool = False) -> dict[str, object]:
    result: dict[str, object] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


def _sign_in(directory: Path) -> dict[str, object]:
    reached(directory).write_text("here\n", encoding="utf-8")
    deadline = time.monotonic() + HELD_AT_MOST_SECONDS
    while not release(directory).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return _text(SIGNED_IN_TEXT)


def main(arguments: list[str]) -> int:
    directory = Path(arguments[0])
    signed_in = False
    for line in sys.stdin:
        payload = json.loads(line)
        if "id" not in payload:
            continue
        if payload["method"] == "initialize":
            result: dict[str, object] = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "expiring-session-mcp-server", "version": "0.0.1"},
            }
        elif payload["params"]["name"] == SIGN_IN_TOOL:
            result = _sign_in(directory)
            signed_in = True
        elif signed_in:
            result = _text(ANSWER_TEXT)
        else:
            result = _text(EXPIRED_TEXT, is_error=True)  # server failure: expired session
        response = {"jsonrpc": "2.0", "id": payload["id"], "result": result}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
