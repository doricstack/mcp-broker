"""Stateless stdio client shim for mcp-broker."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import socket
import sys
import time
from typing import BinaryIO, Sequence
from uuid import uuid4

from mcp_broker.schema import DEFAULT_SOCKET_MAX_RESPONSE_BYTES


class ClientShimError(Exception):
    """Raised when the client shim cannot reach the broker daemon."""


@dataclass(frozen=True)
class ClientShim:
    socket_path: Path
    profile: str | None = None
    session_id: str = field(default_factory=lambda: uuid4().hex)
    # None waits for as long as the broker takes, which a stdio client wants;
    # a test bounds it so a frozen daemon cannot hang the run.
    timeout_seconds: float | None = None

    def forward_payload(self, payload: bytes) -> bytes:
        if not self.socket_path.exists():
            raise ClientShimError(f"broker socket unavailable: {self.socket_path}")
        outbound = _inject_broker_metadata(payload, self.profile, self.session_id)
        # The timeout bounds the whole call, not each socket operation: the
        # clock starts before the connect, so a slow send and a slow answer
        # share one budget instead of getting one each.
        deadline = (
            None
            if self.timeout_seconds is None
            else time.monotonic() + self.timeout_seconds
        )
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                # Every step takes what is left of the budget, and a step that
                # finds nothing left is the timeout the caller is told instead
                # of a socket call made with a zero timeout, which CPython
                # turns into a non-blocking operation.
                if deadline is not None:
                    _set_budget(client, deadline)
                client.connect(str(self.socket_path))
                if deadline is not None:
                    _set_budget(client, deadline)
                client.sendall(outbound)
                return _read_response(client, deadline)
        except TimeoutError as exc:
            raise ClientShimError(
                f"broker did not answer within {self.timeout_seconds} seconds: "
                f"{self.socket_path}"
            ) from exc
        except OSError as exc:
            raise ClientShimError(f"broker socket unavailable: {self.socket_path}") from exc

    def run_stdio(self, stdin: BinaryIO, stdout: BinaryIO) -> None:
        from mcp_broker.client_relay import ClientRelay

        ClientRelay(self, stdout).run(stdin)


# The daemon's own answer limit, imported rather than restated: the writer
# refuses a larger answer and the reader would too, so the two numbers agreeing
# is what keeps a big tool result from ending the session.
MAX_RESPONSE_BYTES = DEFAULT_SOCKET_MAX_RESPONSE_BYTES


def _deadline_spent(remaining: float) -> bool:
    """True once the time left on a deadline is spent.

    Zero counts as spent. A zero timeout would make the socket non-blocking
    and hand back whatever is already buffered, answering after the deadline
    instead of reporting it.
    """
    return remaining <= 0


def _set_budget(client: socket.socket, deadline: float) -> None:
    """Bound the next socket operation by what is left of the deadline.

    A step that finds the budget spent raises the timeout the caller is told,
    rather than passing a zero timeout, which CPython turns into a
    non-blocking operation.
    """
    remaining = deadline - time.monotonic()
    if _deadline_spent(remaining):
        raise TimeoutError("the broker's answer passed its deadline")
    client.settimeout(remaining)


def _read_response(client: socket.socket, deadline: float | None = None) -> bytes:
    """Read one line, or EOF, before ``deadline`` on the monotonic clock.

    A response past ``MAX_RESPONSE_BYTES`` is refused rather than buffered: the
    daemon never writes one, so the bytes are a peer that is not the daemon.
    EOF before a newline is not a response: the bytes held are a tail, and
    returning them would have the relay write them to stdout with no
    terminator, putting the next answer on the same line. The first newline
    ends the frame, so bytes after it never extend or stall this answer.
    """
    chunks: list[bytes] = []
    received = 0
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if _deadline_spent(remaining):
                raise TimeoutError("the broker's answer passed its deadline")
            # A zero timeout would make the socket non-blocking rather than
            # expired, so an expired deadline raises above instead.
            client.settimeout(remaining)
        chunk = client.recv(65536)
        if not chunk:
            return b""
        newline = chunk.find(b"\n")
        piece = chunk if newline == -1 else chunk[: newline + 1]
        received += len(piece)
        if received > MAX_RESPONSE_BYTES:
            raise ClientShimError(
                f"the broker's answer passed {MAX_RESPONSE_BYTES} bytes"
            )
        chunks.append(piece)
        if newline != -1:
            return b"".join(chunks)


def _inject_broker_metadata(payload: bytes, profile: str | None, session_id: str) -> bytes:
    try:
        request = json.loads(payload.decode())
    except (UnicodeDecodeError, ValueError, RecursionError):
        # The daemon answers every one of these with -32700; raising here
        # instead would end the session before it could.
        return payload
    # A tuple, not a set: a method that is not a string (a list, say) must
    # reach the broker for its error answer, not raise TypeError here.
    if not isinstance(request, dict) or request.get("method") not in ("tools/list", "tools/call"):
        return payload
    params = request.get("params")
    if params is None:
        request["params"] = _broker_metadata(profile=profile, session_id=session_id)
    elif isinstance(params, dict):
        if profile is not None and params.get("profile") is None:
            params["profile"] = profile
        if params.get("broker_session_id") is None:
            params["broker_session_id"] = session_id
        if params.get("broker_client_cwd") is None:
            params["broker_client_cwd"] = os.getcwd()
    else:
        return payload
    return json.dumps(request, separators=(",", ":")).encode() + b"\n"


def _broker_metadata(*, profile: str | None, session_id: str) -> dict[str, str]:
    metadata = {"broker_session_id": session_id, "broker_client_cwd": os.getcwd()}
    if profile is not None:
        metadata["profile"] = profile
    return metadata


def _is_jsonrpc_notification(payload: bytes) -> bool:
    try:
        request = json.loads(payload.decode())
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    return isinstance(request, dict) and request.get("jsonrpc") == "2.0" and "id" not in request


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the mcp-broker stdio client shim")
    parser.add_argument("--socket-path", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--session-id")
    args = parser.parse_args(argv)
    try:
        ClientShim(
            socket_path=Path(os.path.expandvars(args.socket_path)).expanduser(),
            profile=args.profile,
            session_id=args.session_id or uuid4().hex,
        ).run_stdio(
            sys.stdin.buffer,
            sys.stdout.buffer,
        )
    except ClientShimError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
