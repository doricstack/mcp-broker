"""Bounded request framing for broker socket connections."""

import socket
import json
from typing import TYPE_CHECKING

from mcp_broker.elicitation import elicitation_scope
from mcp_broker.jsonrpc import JsonRpcResponse, payload_shape_error
from mcp_broker.schema import DEFAULT_SOCKET_MAX_RESPONSE_BYTES

if TYPE_CHECKING:
    from mcp_broker.daemon import BrokerDaemon

from mcp_broker.daemon_errors import BrokerRequestTooLarge


def read_request(connection: socket.socket, *, max_bytes: int, chunk_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        chunk = connection.recv(chunk_bytes)
        if not chunk:
            break
        chunks.append(chunk)
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise BrokerRequestTooLarge(f"Request exceeds {max_bytes} bytes")
        if chunk.endswith(b"\n"):
            break
    return b"".join(chunks)


def handle_connection(daemon: "BrokerDaemon", connection: socket.socket) -> None:
    try:
        raw = daemon._read_request(connection)
    except socket.timeout:
        return
    except BrokerRequestTooLarge as exc:
        _refuse(daemon, connection, -32600, str(exc))
        return
    if not raw:
        return
    try:
        request = json.loads(raw.decode().strip())
    except (UnicodeDecodeError, ValueError, RecursionError):
        # Bytes that are not UTF-8 are not JSON either. So are an integer past
        # the decoder's digit limit, which raises a bare ValueError, and nesting
        # past its depth, which raises RecursionError: each is a parse error the
        # client hears, not a connection dropped without an answer.
        _refuse(daemon, connection, -32700, "Parse error")
        return
    shape_error = payload_shape_error(request)
    if shape_error is not None:
        _refuse(daemon, connection, -32600, shape_error)
    else:
        with elicitation_scope(connection, request, daemon._socket_max_request_bytes):
            response = daemon._handle_request(request)
        if response is not None:
            daemon._send_response(connection, response)
        daemon._write_request_log_safely(request.get("id"), request.get("method"), response)
        if request.get("method") == "broker/stop":
            daemon._wake_server()


def _refuse(daemon: "BrokerDaemon", connection: socket.socket, code: int, message: str) -> None:
    response = JsonRpcResponse.error(None, code, message).to_mapping()
    daemon._send_response(connection, response)
    daemon._write_request_log_safely(None, None, response)


def send_response(connection: socket.socket, response: dict[str, object]) -> None:
    encoded = json.dumps(response, sort_keys=True).encode() + b"\n"
    if len(encoded) > DEFAULT_SOCKET_MAX_RESPONSE_BYTES:
        # Every client refuses an answer past this size, so writing it would end
        # the session with no error the caller could act on. The request's own
        # id names the call that failed, but the id is encoded again here, so a
        # string id whose escaped form is huge would make the refusal oversized
        # too. Past the limit a second time, the id is dropped rather than
        # pushing the refusal past the same ceiling.
        refusal = _encoded_error(
            response.get("id"),
            f"the answer passed {DEFAULT_SOCKET_MAX_RESPONSE_BYTES} bytes",
        )
        if len(refusal) > DEFAULT_SOCKET_MAX_RESPONSE_BYTES:
            refusal = _encoded_error(
                None, f"the answer passed {DEFAULT_SOCKET_MAX_RESPONSE_BYTES} bytes"
            )
        encoded = refusal
    try:
        connection.sendall(encoded)
    except (BrokenPipeError, ConnectionResetError):
        return


def _encoded_error(identifier: object, message: str) -> bytes:
    return json.dumps(
        JsonRpcResponse.error(identifier, -32603, message).to_mapping(),
        sort_keys=True,
    ).encode() + b"\n"
