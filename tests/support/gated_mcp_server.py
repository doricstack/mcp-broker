"""A real stdio MCP server whose slow moments a test opens and closes with files.

Run as an upstream: `python gated_mcp_server.py <directory> [--hold-requests]
[--hold-stop]`. It writes `<name>.reached` when it gets to a held moment and goes
on when the test creates `<name>.release`.
"""

from __future__ import annotations

import json
from pathlib import Path
import signal
import sys
import time

REQUEST = "request"
STOP = "stop"
REQUEST_LOG = "requests.log"
CALL_LOG = "calls.log"
HOLD_REQUESTS = "--hold-requests"
HOLD_STOP = "--hold-stop"
# A test that dies without releasing a moment must not leave the server behind.
HELD_AT_MOST_SECONDS = 30.0


def reached(directory: Path, name: str) -> Path:
    return directory / f"{name}.reached"


def release(directory: Path, name: str) -> Path:
    return directory / f"{name}.release"


def _hold(directory: Path, name: str) -> None:
    # One line for each server that got here, so a test can count them.
    with reached(directory, name).open("a", encoding="utf-8") as marker:
        marker.write("here\n")
    deadline = time.monotonic() + HELD_AT_MOST_SECONDS
    while not release(directory, name).exists() and time.monotonic() < deadline:
        time.sleep(0.01)


def _result(method: str) -> dict[str, object]:
    if method == "initialize":
        return {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "gated-mcp-server", "version": "0.0.1"},
        }
    if method == "tools/list":
        return {"tools": [{"name": "slow", "inputSchema": {"type": "object"}}]}
    return {"content": [{"type": "text", "text": "done"}]}


def _serve(directory: Path, *, hold_requests: bool) -> None:
    for line in sys.stdin:
        payload = json.loads(line)
        if "id" not in payload:
            continue
        method = str(payload["method"])
        with (directory / REQUEST_LOG).open("a", encoding="utf-8") as log:
            log.write(method + "\n")
        if method == "tools/call":
            with (directory / CALL_LOG).open("a", encoding="utf-8") as log:
                log.write(json.dumps(payload["params"]) + "\n")
        if hold_requests and method != "initialize":
            _hold(directory, REQUEST)
        response = {"jsonrpc": "2.0", "id": payload["id"], "result": _result(method)}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


def main(arguments: list[str]) -> int:
    directory = Path(arguments[0])
    hold_stop = HOLD_STOP in arguments

    def stop_when_released(*_signal: object) -> None:
        _hold(directory, STOP)
        raise SystemExit(0)

    if hold_stop:
        signal.signal(signal.SIGTERM, stop_when_released)
    _serve(directory, hold_requests=HOLD_REQUESTS in arguments)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
