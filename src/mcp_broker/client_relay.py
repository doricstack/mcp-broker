"""Multiplex tool requests while stdin continues accepting approval replies."""

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import socket
import threading
import time
from typing import Any, BinaryIO, TYPE_CHECKING

from mcp_broker.schema import DEFAULT_SOCKET_MAX_RESPONSE_BYTES

if TYPE_CHECKING:
    from mcp_broker.client import ClientShim


class ClientRelay:
    def __init__(self, shim: "ClientShim", stdout: BinaryIO,
                 response_limit: int = DEFAULT_SOCKET_MAX_RESPONSE_BYTES):
        self.shim = shim
        self.stdout = stdout
        self.response_limit = response_limit
        self.capabilities: dict[str, Any] = {}
        self._pending: dict[str, tuple[socket.socket, float | None]] = {}
        self._lock = threading.Lock()
        self._output_lock = threading.Lock()
        self._eof = False

    def run(self, stdin: BinaryIO) -> None:
        from mcp_broker.client import _inject_broker_metadata, _is_jsonrpc_notification

        with ThreadPoolExecutor(thread_name_prefix="broker-client") as executor:
            futures = []
            try:
                for payload in stdin:
                    request = _decode(payload)
                    method = request.get("method")
                    if method is None and "id" in request and ("result" in request or "error" in request):
                        self._reply(request)
                        continue
                    if method in ("tools/call", "tools/list") and self.capabilities:
                        outbound = _decode(_inject_broker_metadata(
                            payload, self.shim.profile, self.shim.session_id))
                        if isinstance(outbound.get("params"), dict):
                            outbound["params"]["broker_client_capabilities"] = self.capabilities
                        futures = [future for future in futures if not _completed(future)]
                        futures.append(executor.submit(self._exchange, outbound))
                        continue
                    response = self.shim.forward_payload(payload)
                    if not response:
                        # The daemon closed before returning a response. A
                        # request with an id has to hear that, or the MCP
                        # client waits for its own timeout; a notification has
                        # no answer to give, so it hears nothing.
                        if "id" in request:
                            self._write(_encode({
                                "jsonrpc": "2.0",
                                "id": request.get("id"),
                                "error": {
                                    "code": -32000,
                                    "message": "Broker closed before returning a response",
                                },
                            }))
                        continue
                    if method == "initialize" and "result" in _decode(response):
                        params = request.get("params")
                        caps = params.get("capabilities") if isinstance(params, dict) else None
                        value = caps.get("elicitation") if isinstance(caps, dict) else None
                        self.capabilities = {"elicitation": value} if isinstance(value, dict) else {}
                    if not _is_jsonrpc_notification(payload):
                        self._write(response)
            finally:
                with self._lock:
                    self._eof = True
                    pending = list(self._pending.items())
                    self._pending.clear()
                for request_id, (connection, deadline) in pending:
                    self._send_closed(connection, request_id, deadline)
            for future in futures:
                future.result()

    def _reply(self, response: dict[str, Any]) -> None:
        request_id = response.get("id")
        if not isinstance(request_id, str):
            return
        with self._lock:
            entry = self._pending.pop(request_id, None)
        if entry is None:
            return
        connection, deadline = entry
        try:
            _send_bounded(connection, _encode(response), deadline)
        except OSError:
            # The call already timed out or closed. A late approval never starts a new call.
            logging.getLogger(__name__).debug("Discarded reply for a closed broker call")

    def _exchange(self, request: dict[str, Any]) -> None:
        from mcp_broker.client import ClientShimError
        from mcp_broker.client import _set_budget

        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                # The configured timeout bounds this path too: it is the one a
                # negotiated elicitation takes, and a silent daemon would hold
                # the worker forever otherwise. Unset (the stdio default) still
                # waits as long as the approval takes. The clock starts before
                # the connect, as the shim's does, so the connect, the send and
                # the answer share one budget instead of getting one each.
                deadline = (
                    None if self.shim.timeout_seconds is None
                    else time.monotonic() + self.shim.timeout_seconds
                )
                if deadline is not None:
                    _set_budget(connection, deadline)
                connection.connect(str(self.shim.socket_path))
                _send_bounded(connection, _encode(request), deadline)
                try:
                    self._receive(connection, request.get("id"), deadline)
                finally:
                    with self._lock:
                        self._pending = {key: value for key, value in self._pending.items()
                                         if value[0] is not connection}
        except TimeoutError:
            # One answer for a missed deadline, whether the spent check caught
            # it or a step ran out: the host should not have to read a
            # transport failure when the budget is what ended the call.
            self._write(_encode({"jsonrpc": "2.0", "id": request.get("id"),
                "error": {"code": -32000, "message": "Broker call passed its deadline"}}))
        except (OSError, ClientShimError) as exc:
            self._write(_encode({"jsonrpc": "2.0", "id": request.get("id"),
                "error": {"code": -32000, "message": f"Broker transport failed: {exc}"}}))

    def _receive(
        self, connection: socket.socket, request_id: object, deadline: float | None = None
    ) -> None:
        from mcp_broker.client import ClientShimError

        buffer = b""
        while True:
            payload, buffer = _read_frame(
                connection, self.response_limit, deadline, buffer)
            if not payload:
                raise ClientShimError("Broker closed before returning a response")
            response = _decode(payload)
            if response.get("method") == "elicitation/create" and isinstance(response.get("id"), str):
                with self._lock:
                    eof = self._eof
                    if not eof:
                        self._pending[response["id"]] = (connection, deadline)
                if eof:
                    self._send_closed(connection, response["id"], deadline)
                else:
                    self._write(payload)
                continue
            id_matches = response.get("id") == request_id or (
                "id" in response and response["id"] is None and "error" in response
            )
            if (response.get("jsonrpc") != "2.0" or not id_matches or "method" in response
                    or ("result" in response) == ("error" in response)):
                raise ClientShimError("Broker returned an invalid response")
            self._write(payload)
            return

    def _send_closed(
        self, connection: socket.socket, request_id: str, deadline: float | None = None
    ) -> None:
        try:
            _send_bounded(
                connection,
                _encode({"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32000, "message": "Host input closed during elicitation"}}),
                deadline,
            )
        except OSError:
            logging.getLogger(__name__).debug("Broker call closed before host EOF notification")

    def _write(self, payload: bytes) -> None:
        with self._output_lock:
            self.stdout.write(payload)
            self.stdout.flush()


def _send_bounded(
    connection: socket.socket, payload: bytes, deadline: float | None
) -> None:
    from mcp_broker.client import _set_budget

    if deadline is not None:
        _set_budget(connection, deadline)
    connection.sendall(payload)


def _encode(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode() + b"\n"


def _read_frame(
    connection: socket.socket, limit: int, deadline: float | None, buffer: bytes
) -> tuple[bytes, bytes]:
    """One newline-terminated frame, and whatever followed it.

    A buffered ``readline`` loops inside itself, so a peer that sends a byte at
    a time never lets a per-read timeout fire. Reading the socket here means
    the deadline is checked between reads, and each read is bounded by what is
    left of it. One read can also return more than one frame, so the rest of it
    is returned for the next call rather than folded into this answer. An empty
    frame is EOF before a frame.
    """
    from mcp_broker.client import ClientShimError
    from mcp_broker.client import _deadline_spent

    buf = bytearray()
    chunk = buffer
    while True:
        remaining: float | None = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if _deadline_spent(remaining):
                raise TimeoutError("the broker's answer passed its deadline")
        newline = chunk.find(b"\n")
        if newline != -1:
            end = len(buf) + newline + 1
            if limit < end:
                raise ClientShimError("Broker response exceeds message size limit")
            buf.extend(chunk[: newline + 1])
            return bytes(buf), chunk[newline + 1 :]
        buf.extend(chunk)
        if limit < len(buf):
            raise ClientShimError("Broker response exceeds message size limit")
        if remaining is not None:
            connection.settimeout(remaining)
        chunk = connection.recv(65536)
        if not chunk:
            # EOF before the newline that ends the frame. The bytes held are a
            # tail, not a frame: writing them would put the next answer on the
            # same line, and a truncated body is not a response. The empty frame
            # is how the caller learns the stream ended.
            return b"", b""


def _decode(payload: bytes) -> dict[str, Any]:
    """A payload as a JSON object, or an empty one when it cannot be read.

    These two lines are the second half of the frame ceiling. The bytes are
    bounded by ``response_limit`` before they get here, so the body is
    bounded too; a peer can nest within that.
    """
    try:
        value = json.loads(payload)
    except (ValueError, UnicodeDecodeError, RecursionError):
        # Nesting past the decoder's depth raises RecursionError rather than a
        # ValueError on the interpreters the broker supports. It is a body this
        # relay cannot route, not a reason to end the session.
        return {}
    return value if isinstance(value, dict) else {}


def _completed(future) -> bool:
    if not future.done():
        return False
    future.result()
    return True
