"""Socket framing, cumulative limits, and persisted error accounting."""

import json
from pathlib import Path
import shutil
import socket
import tempfile
import threading

import pytest

from mcp_broker.daemon import BrokerDaemon
from mcp_broker.daemon_errors import BrokerRequestTooLarge
from mcp_broker.daemon_socket import _encoded_error, read_request, send_response
from mcp_broker.schema import DEFAULT_SOCKET_MAX_RESPONSE_BYTES


pytestmark = pytest.mark.unit


class ChunkedConnection:
    """Return bounded fragments without depending on OS packet coalescing."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)
        self.read_sizes: list[int] = []
        self.sent = b""

    def recv(self, size: int) -> bytes:
        self.read_sizes.append(size)
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if len(chunk) > size:
            self.chunks.insert(0, chunk[size:])
        return chunk[:size]

    def sendall(self, data: bytes) -> None:
        self.sent += data


def test_read_request_accepts_exact_limit_and_preserves_fragment_bytes() -> None:
    connection = ChunkedConnection([b"ab", b"cd", b"\n", b"unread"])

    assert read_request(connection, max_bytes=5, chunk_bytes=2) == b"abcd\n"
    assert connection.read_sizes == [2, 2, 2]
    assert connection.chunks == [b"unread"]


def test_read_request_rejects_cumulative_limit_before_reading_more() -> None:
    connection = ChunkedConnection([b"ab", b"cd", b"e\n", b"unread"])

    with pytest.raises(BrokerRequestTooLarge) as caught:
        read_request(connection, max_bytes=5, chunk_bytes=2)

    assert str(caught.value) == "Request exceeds 5 bytes"
    assert connection.read_sizes == [2, 2, 2]
    assert connection.chunks == [b"unread"]


def test_send_response_uses_sorted_json_and_one_line_terminator() -> None:
    connection = ChunkedConnection([])
    response = {"result": {"z": "caf\u00e9", "a": "line\nbreak"}, "id": 7}

    send_response(connection, response)

    assert connection.sent == (
        b'{"id": 7, "result": {"a": "line\\nbreak", "z": "caf\\u00e9"}}\n'
    )
    assert connection.sent.count(b"\n") == 1
    assert json.loads(connection.sent) == response


def test_handle_connection_preserves_a_raw_utf8_request_id(tmp_path: Path) -> None:
    daemon = BrokerDaemon(runtime_root=tmp_path, socket_path=tmp_path / "broker.sock")
    connection = ChunkedConnection([b' {"id":"caf\xc3\xa9","method":"unknown"} \n'])

    assert daemon._handle_connection(connection) is None

    assert json.loads(connection.sent) == {"id": "caf\u00e9", "error": {"code": "unknown_method"}}
    assert connection.sent == b'{"error": {"code": "unknown_method"}, "id": "caf\\u00e9"}\n'
    snapshot = json.loads(daemon.status_snapshot_path.read_text(encoding="utf-8"))
    assert snapshot["requests_total"] == 1
    assert snapshot["request_errors_total"] == 1


def test_the_refusal_bytes_are_sorted_json_on_one_line() -> None:
    # The refusal is compared as bytes in a few places, so its key order is part
    # of the contract: insertion order puts "jsonrpc" first and turns an
    # otherwise identical refusal into different bytes.
    assert _encoded_error(7, "m") == (
        b'{"error": {"code": -32603, "message": "m"}, "id": 7, "jsonrpc": "2.0"}\n'
    )


def test_a_refusal_exactly_at_the_cap_keeps_the_id_it_names() -> None:
    # The second ceiling is checked past the limit, not at it: a refusal that
    # lands exactly on the cap still names the call it answers.
    message = f"the answer passed {DEFAULT_SOCKET_MAX_RESPONSE_BYTES} bytes"
    empty = len(_encoded_error("", message))
    identifier = "i" * (DEFAULT_SOCKET_MAX_RESPONSE_BYTES - empty)
    assert len(_encoded_error(identifier, message)) == DEFAULT_SOCKET_MAX_RESPONSE_BYTES
    connection = ChunkedConnection([])

    send_response(connection, {
        "jsonrpc": "2.0",
        "id": identifier,
        "result": {"body": "x" * DEFAULT_SOCKET_MAX_RESPONSE_BYTES},
    })

    assert json.loads(connection.sent)["id"] == identifier


def test_a_stop_request_wakes_the_server_on_its_own_socket() -> None:
    # The stop answers first and then pokes the accept loop through the socket
    # the daemon serves, so a listener standing in for that loop sees the wake.
    # An AF_UNIX path is capped near 104 bytes, which pytest's tmp_path can
    # pass, so the socket lives in a short directory of its own.
    directory = Path(tempfile.mkdtemp(prefix="mb-", dir="/tmp"))
    try:
        daemon = BrokerDaemon(runtime_root=directory, socket_path=directory / "broker.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(daemon.socket_path))
        listener.listen(1)
        listener.settimeout(5)
        daemon._server = listener
        wake: list[bytes] = []

        def serve_wake() -> None:
            client, _ = listener.accept()
            with client:
                wake.append(client.recv(4096))
                client.sendall(b'{"jsonrpc":"2.0","id":null,"result":{}}\n')

        thread = threading.Thread(target=serve_wake, daemon=True)
        thread.start()
        connection = ChunkedConnection([b'{"jsonrpc":"2.0","id":1,"method":"broker/stop"}\n'])
        try:
            daemon._handle_connection(connection)
        finally:
            daemon._server = None
            thread.join(5)
            listener.close()
    finally:
        shutil.rmtree(directory, ignore_errors=True)

    assert json.loads(wake[0]) == {"method": "broker/wake"}
    assert json.loads(connection.sent)["id"] == 1


@pytest.mark.parametrize(
    ("payload", "limit", "code", "message"),
    [
        (b'{"id":', 64, -32700, "Parse error"),
        (b'{"id":"\xff"}\n', 64, -32700, "Parse error"),
        (b"1" * 5000 + b"\n", 6000, -32700, "Parse error"),
        # Python 3.14 decodes 100,000 levels; every version refuses a million.
        (b"[" * 1_000_000 + b"]" * 1_000_000 + b"\n", 3_000_000, -32700, "Parse error"),
        (b"[1, 2]\n", 64, -32600, "json-rpc batches are not supported"),
        (b"42\n", 64, -32600, "json-rpc payload must be an object"),
        (b"123456\n", 5, -32600, "Request exceeds 5 bytes"),
    ],
    ids=["truncated-json", "not-utf8", "huge-int", "deep-nesting", "array", "number", "too-large"],
)
def test_connection_errors_are_persisted_as_errors(
    tmp_path: Path, payload: bytes, limit: int, code: int, message: str
) -> None:
    daemon = BrokerDaemon(runtime_root=tmp_path, socket_path=tmp_path / "broker.sock")
    daemon._socket_max_request_bytes = limit
    connection = ChunkedConnection([payload])

    daemon._handle_connection(connection)

    assert json.loads(connection.sent) == {
        "jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}
    }
    snapshot = json.loads(daemon.status_snapshot_path.read_text(encoding="utf-8"))
    assert snapshot["requests_total"] == 1
    assert snapshot["request_errors_total"] == 1
    assert snapshot["last_request_status"] == "error"
    records = [json.loads(line) for line in daemon.log_path.read_text(encoding="utf-8").splitlines()]
    assert [(row["event"], row["status"], row["request_id"], row["method"]) for row in records] == [
        ("request.handled", "error", None, None)
    ]


def test_handle_connection_ignores_empty_close(tmp_path: Path) -> None:
    daemon = BrokerDaemon(runtime_root=tmp_path, socket_path=tmp_path / "broker.sock")
    connection = ChunkedConnection([])

    assert daemon._handle_connection(connection) is None
    assert connection.sent == b""
    assert not daemon.status_snapshot_path.exists()
