"""Host replies stay attached to their originating broker connection."""

from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
import json
import logging
import os
from pathlib import Path
from queue import Queue
import shutil
import socket
import sys
import tempfile
import threading
import time
from threading import current_thread
from types import FrameType
from typing import NamedTuple
from uuid import uuid4

import pytest

from mcp_broker.client import ClientShim, ClientShimError
from mcp_broker.client_relay import ClientRelay, _completed, _decode, _encode

pytestmark = pytest.mark.unit


def wire(message):
    return json.dumps(message).encode() + b"\n"


class SocketCall(NamedTuple):
    """One call on a real socket, as it was when the call finished."""

    connection: socket.socket
    name: str
    timeout: float | None
    lock_free: bool


@contextmanager
def socket_calls(relay: ClientRelay | None = None) -> Iterator[list[SocketCall]]:
    """Every bounded step this thread takes on a real socket meanwhile.

    The interpreter reports each call and nothing is replaced. ``timeout`` is
    the one in force for the step, and the one just set for ``settimeout``.
    """
    calls: list[SocketCall] = []

    def watch(_frame: FrameType, event: str, argument: object) -> None:
        if event not in ("c_return", "c_exception"):
            return
        connection = getattr(argument, "__self__", None)
        name = getattr(argument, "__name__", "")
        if isinstance(connection, socket.socket) and name in (
            "settimeout", "connect", "sendall", "recv",
        ):
            lock_free = relay is None or not relay._lock.locked()
            calls.append(SocketCall(connection, name, connection.gettimeout(), lock_free))

    previous_profile = sys.getprofile()
    sys.setprofile(watch)
    try:
        yield calls
    finally:
        sys.setprofile(previous_profile)


@contextmanager
def connected_pair(
    kind: socket.SocketKind = socket.SOCK_STREAM,
) -> Iterator[tuple[socket.socket, socket.socket]]:
    """The relay's end and the broker's end of one real connection."""
    connection, broker = socket.socketpair(socket.AF_UNIX, kind)
    with connection, broker:
        broker.settimeout(5)
        yield connection, broker


def received_after_close(connection: socket.socket, broker: socket.socket) -> bytes:
    """Everything the relay put on the wire, read by the broker up to EOF."""
    connection.close()
    received = b""
    while chunk := broker.recv(65536):
        received += chunk
    return received


@contextmanager
def listener_answering(answer: bytes) -> Iterator[tuple[Path, list[bytes]]]:
    """A real listener that reads one request line and answers these bytes."""
    directory = Path(tempfile.mkdtemp(prefix="relay-", dir="/tmp"))
    path = directory / "b.sock"
    requests: list[bytes] = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen(1)
        listener.settimeout(5)

        def answer_one() -> None:
            try:
                accepted, _ = listener.accept()
            except OSError:
                return
            with accepted:
                accepted.settimeout(5)
                with accepted.makefile("rb") as lines:
                    requests.append(lines.readline())
                accepted.sendall(answer)

        thread = threading.Thread(target=answer_one, daemon=True)
        thread.start()
        try:
            yield path, requests
        finally:
            thread.join(6)
            shutil.rmtree(directory, ignore_errors=True)


class FiniteStream(BytesIO):
    """Reject reads past the scripted exchange and record how they were asked."""

    def __init__(self, payload):
        super().__init__(payload)
        self.reads = 0
        self.saw_eof = False

    def recv(self, size):
        assert size > 0, "a read of zero bytes is not a read"
        assert not self.saw_eof, "relay read again after broker EOF"
        self.reads += 1
        payload = super().read(size)
        self.saw_eof = not payload
        return payload


class FiniteConnection:
    """Socket boundary with finite input and no blocking operations."""

    def __init__(self, payload=b""):
        self.stream = FiniteStream(payload)
        self.sent = []
        self.addresses = []
        self.thread_names = []
        self.timeouts = []
        self.closed = False

    def settimeout(self, value):
        assert isinstance(value, (int, float)), f"timeout must be numeric, got {value!r}"
        self.timeouts.append(value)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.closed = True

    def connect(self, address):
        self.addresses.append(address)
        self.thread_names.append(current_thread().name)

    def recv(self, size):
        return self.stream.recv(size)

    def sendall(self, payload):
        self.sent.append(payload)


class RecordingShim:
    """Record plain forwarding without opening a socket or waiting for a reply."""

    def __init__(self, response):
        self.response = response
        self.forwarded = []

    def forward_payload(self, payload):
        self.forwarded.append(payload)
        return self.response


class NonblockingFuture(Future):
    """An unfinished result lookup is a contract failure, never a test hang."""

    def result(self, timeout=None):
        assert self.done(), "relay waited for an unfinished future"
        return super().result(timeout=timeout)


def test_completed_leaves_unfinished_work_pending_without_waiting():
    future = NonblockingFuture()
    assert _completed(future) is False
    assert not future.done()
    assert not future.cancelled()


def test_encode_emits_compact_ascii_escaped_json_with_one_newline():
    value = {"id": "caf\u00e9", "result": [1, True, None, "line\nnext"]}
    encoded = _encode(value)
    assert encoded == b'{"id":"caf\\u00e9","result":[1,true,null,"line\\nnext"]}\n'
    assert encoded.count(b"\n") == 1
    assert json.loads(encoded) == value
    assert _encode({"text": "\U0001f680\ud800"}) == b'{"text":"\\ud83d\\ude80\\ud800"}\n'


def test_new_relay_has_open_host_input():
    relay = ClientRelay(ClientShim(Path("unused.sock")), BytesIO())
    assert relay._eof is False
    assert relay.capabilities == {}
    assert relay._pending == {}


def test_receive_reports_exact_early_close_error_and_writes_nothing():
    peer = FiniteConnection()
    output = BytesIO()
    relay = ClientRelay(ClientShim(Path("unused.sock")), output)
    with pytest.raises(ClientShimError, match="^Broker closed before returning a response$"):
        relay._receive(peer, "call")
    assert peer.stream.reads == 1
    assert output.getvalue() == b""


@pytest.mark.parametrize("over_limit", [False, True])
def test_receive_enforces_exact_byte_limit_and_stops_after_final_response(over_limit):
    payload = b'{"jsonrpc":"2.0","id":"call","result":{"text":"\xc3\xa9"}}\n'
    limit = len(payload) - int(over_limit)
    peer = FiniteConnection(payload)
    output = BytesIO()
    relay = ClientRelay(ClientShim(Path("unused.sock")), output, response_limit=limit)
    if over_limit:
        with pytest.raises(ClientShimError, match="^Broker response exceeds message size limit$"):
            relay._receive(peer, "call")
        assert output.getvalue() == b""
    else:
        result = relay._receive(peer, "call")
        assert result is None
        assert output.getvalue() == payload
    assert peer.stream.reads == 1


def test_read_frame_stops_when_the_deadline_passed_before_the_first_read() -> None:
    # The deadline is checked between reads, so one that expired before the
    # first read ends the frame without taking a byte off the socket. The peer
    # is finite: a reader that adds the clock to the deadline instead of
    # subtracting it treats a past deadline as years in the future and drains
    # the answer here rather than waiting on a real reply.
    from mcp_broker.client_relay import _read_frame

    peer = FiniteConnection(b"late\n")

    with pytest.raises(TimeoutError, match="^the broker's answer passed its deadline$"):
        _read_frame(peer, 1024, time.monotonic() - 1, b"")

    assert peer.stream.reads == 0


def test_receive_refuses_a_frame_past_the_limit_before_a_newline() -> None:
    # A peer that is not the daemon can send bytes with no newline in them. The
    # buffer is bounded rather than grown until a frame ends.
    peer = FiniteConnection(b"x" * 33)
    relay = ClientRelay(ClientShim(Path("unused.sock")), BytesIO(), response_limit=32)
    with pytest.raises(ClientShimError, match="^Broker response exceeds message size limit$"):
        relay._receive(peer, "call")
    assert peer.stream.reads == 1


def test_receive_forwards_prompt_then_final_response_without_reading_again():
    prompt = b'{"id":"approval","method":"elicitation/create"}\n'
    final = b'{"jsonrpc":"2.0","id":"call","result":{}}\n'
    peer = FiniteConnection(prompt + final)
    output = BytesIO()
    relay = ClientRelay(ClientShim(Path("unused.sock")), output)
    relay._receive(peer, "call")
    assert output.getvalue() == prompt + final
    # Both frames arrived in one read; the second is taken from the buffer, so
    # the relay never asks the socket for more after the final answer.
    assert peer.stream.reads == 1
    assert peer.sent == []
    assert relay._pending == {"approval": (peer, None)}


@pytest.mark.parametrize("reply,expected", [
    ({"result": {"action": "decline"}},
     b'{"jsonrpc":"2.0","id":"approval","result":{"action":"decline"}}\n'),
    ({"error": {"code": -32601, "message": "declined"}},
     b'{"jsonrpc":"2.0","id":"approval","error":{"code":-32601,"message":"declined"}}\n'),
])
def test_run_routes_each_host_reply_and_reaches_eof_without_forwarding(reply, expected):
    shim = RecordingShim(b'{"jsonrpc":"2.0","id":"wrong","result":{}}\n')
    output = BytesIO()
    peer = FiniteConnection()
    relay = ClientRelay(shim, output)
    relay._pending["approval"] = (peer, None)
    relay.run(BytesIO(wire({"jsonrpc": "2.0", "id": "approval", **reply})))
    assert peer.sent == [expected]
    assert shim.forwarded == []
    assert output.getvalue() == b""
    assert relay._pending == {}
    assert relay._eof is True


@pytest.mark.parametrize("frame", [
    {"jsonrpc": "2.0", "id": "call", "method": "ping", "result": {}},
    {"jsonrpc": "2.0", "id": "call", "method": "ping", "error": {}},
    {"jsonrpc": "2.0", "id": "call"},
    {"jsonrpc": "2.0", "result": {}},
])
def test_run_does_not_consume_non_reply_frames(frame):
    response = b'{"jsonrpc":"2.0","id":"call","result":{}}\n'
    shim = RecordingShim(response)
    output = BytesIO()
    relay = ClientRelay(shim, output)
    payload = wire(frame)
    relay.run(BytesIO(payload))
    assert shim.forwarded == [payload]
    assert output.getvalue() == (response if "id" in frame else b"")
    assert relay._eof is True


def test_run_answers_a_request_with_an_id_when_the_broker_closes_mid_answer():
    """The shim returns no bytes when the daemon closes before the answer, and
    a relayed request must not be left hanging for the MCP client's own
    timeout: it gets the same -32000 the elicitation path answers."""
    shim = RecordingShim(b"")
    output = BytesIO()
    relay = ClientRelay(shim, output)
    payload = wire({"jsonrpc": "2.0", "id": "call", "method": "ping"})

    relay.run(BytesIO(payload))

    assert shim.forwarded == [payload]
    assert json.loads(output.getvalue()) == {"jsonrpc": "2.0", "id": "call", "error": {
        "code": -32000, "message": "Broker closed before returning a response"}}
    assert output.getvalue().count(b"\n") == 1


def test_run_leaves_a_notification_unanswered_when_the_broker_closes_mid_answer():
    """A notification has no id, so an answer to it would be an unsolicited
    extra response on the wire, exactly as on the answered path."""
    shim = RecordingShim(b"")
    output = BytesIO()
    relay = ClientRelay(shim, output)
    payload = wire({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}})

    relay.run(BytesIO(payload))

    assert shim.forwarded == [payload]
    assert output.getvalue() == b""
    assert relay._eof is True


def test_run_keeps_reading_after_every_line_it_answers_itself():
    # A host reply, a negotiated tool call handed to a worker, and a request
    # the broker left unanswered are each answered without falling through to
    # the plain forward. Each must leave the loop reading, so the plain forward
    # that follows all three is still answered. The broker is a real socket
    # that answers by request id, so the worker and the loop can connect in any
    # order.
    path = Path("/tmp") / f"mb-continue-{uuid4().hex}.sock"
    served = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(5)

        def serve():
            while len(served) < 3:
                connection, _ = listener.accept()
                with connection, connection.makefile("rb") as stream:
                    request = json.loads(stream.readline())
                    served.append(request["id"])
                    if request["id"] == "lost":
                        # A closed broker: read the request, answer nothing.
                        continue
                    connection.sendall(wire({"jsonrpc": "2.0", "id": request["id"],
                                             "result": {"done": request["id"]}}))

        server = ThreadPoolExecutor(max_workers=1).submit(serve)
        left, right = socket.socketpair()
        output = BytesIO()
        relay = ClientRelay(ClientShim(path, profile="test", session_id="session"), output)
        relay.capabilities = {"elicitation": {}}
        relay._pending["approval"] = (left, None)
        lines = [
            wire({"jsonrpc": "2.0", "id": "approval", "result": {"action": "accept"}}),
            wire({"jsonrpc": "2.0", "id": "call", "method": "tools/call",
                  "params": {"name": "sample"}}),
            wire({"jsonrpc": "2.0", "id": "lost", "method": "ping"}),
            wire({"jsonrpc": "2.0", "id": "last", "method": "ping"}),
        ]
        try:
            with left, right:
                relay.run(BytesIO(b"".join(lines)))
                right.settimeout(3)
                reply = json.loads(right.recv(4096))
            server.result(timeout=6)
        finally:
            path.unlink(missing_ok=True)
            listener.close()
            if not server.done():
                server.cancel()

    assert reply == {"jsonrpc": "2.0", "id": "approval", "result": {"action": "accept"}}
    assert sorted(served) == ["call", "last", "lost"]
    answers = {answer["id"]: answer for answer in
               (json.loads(line) for line in output.getvalue().splitlines())}
    assert answers["lost"]["error"] == {
        "code": -32000, "message": "Broker closed before returning a response"}
    assert answers["last"] == {"jsonrpc": "2.0", "id": "last", "result": {"done": "last"}}
    assert answers["call"] == {"jsonrpc": "2.0", "id": "call", "result": {"done": "call"}}
    assert relay._pending == {}
    assert relay._eof is True


@pytest.mark.parametrize("method", ["tools/call", "tools/list"])
def test_run_finishes_worker_exchange_with_named_thread_and_exact_wire_bytes(monkeypatch, method):
    response = b'{"jsonrpc":"2.0","id":"call","result":{}}\n'
    peer = FiniteConnection(response)
    monkeypatch.setattr("mcp_broker.client_relay.socket.socket", lambda *_args: peer)
    shim = ClientShim(Path("broker.sock"), profile="test", session_id="session",
                      timeout_seconds=7)
    output = BytesIO()
    relay = ClientRelay(shim, output)
    relay.capabilities = {"elicitation": {}}
    # Supply metadata so the expected wire bytes are independent of the host cwd.
    params = {"profile": "test", "broker_session_id": "session", "broker_client_cwd": "."}
    relay.run(BytesIO(wire({"jsonrpc": "2.0", "id": "call", "method": method, "params": params})))
    expected = (
        b'{"jsonrpc":"2.0","id":"call","method":"' + method.encode("ascii")
        + b'","params":{"profile":"test","broker_session_id":"session",'
        b'"broker_client_cwd":".","broker_client_capabilities":{"elicitation":{}}}}\n'
    )
    assert peer.sent == [expected]
    assert peer.addresses == [str(shim.socket_path)]
    # One budget covers the connect, the send and the read: each step gets
    # what is left of it, so there is one positive timeout per step, at most
    # the configured one, and none grows.
    assert len(peer.timeouts) == 3
    assert all(0 < timeout <= 7 for timeout in peer.timeouts)
    assert peer.timeouts == sorted(peer.timeouts, reverse=True)
    assert len(peer.thread_names) == 1
    assert peer.thread_names[0].startswith("broker-client_")
    assert peer.closed
    assert output.getvalue() == response
    assert relay._eof is True


class HostOutput(BytesIO):
    """Expose flushed messages to the host without polling or sleeps."""

    def __init__(self):
        super().__init__()
        self.messages = Queue()
        self.offset = 0

    def flush(self):
        payload = self.getvalue()[self.offset:]
        self.offset += len(payload)
        self.messages.put(json.loads(payload))

    def read_message(self):
        return self.messages.get(timeout=3)


@pytest.fixture
def broker_peer():
    path = Path("/tmp") / f"mb-contract-{uuid4().hex}.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(3)
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = []

            def start(handler):
                def serve():
                    connection, _ = listener.accept()
                    with connection:
                        connection.settimeout(3)
                        with connection.makefile("rb") as stream:
                            handler(connection, stream)

                future = executor.submit(serve)
                futures.append(future)
                return future

            try:
                yield path, start
            finally:
                path.unlink(missing_ok=True)
                for future in futures:
                    future.result(timeout=4)


@pytest.mark.parametrize("reply", [
    {"result": {"action": "decline"}},
    {"error": {"code": -32601, "message": "Host declined review"}},
])
def test_run_multiplexes_calls_and_routes_approval_only_to_its_socket(broker_peer, reply):
    path, start = broker_peer
    output = HostOutput()
    relay = ClientRelay(ClientShim(path, profile="test", session_id="session"), output)
    capabilities = {"elicitation": {"form": {}}}
    requests = Queue()
    replies = Queue()

    def initialize(connection, stream):
        request = json.loads(stream.readline())
        assert request["method"] == "initialize"
        connection.sendall(wire({"jsonrpc": "2.0", "id": "init", "result": {}}))

    def tool(connection, stream):
        request = json.loads(stream.readline())
        requests.put(request)
        if request["method"] == "tools/call":
            prompt_id = f"approval-{request['id']}"
            connection.sendall(wire({"jsonrpc": "2.0", "id": prompt_id,
                                     "method": "elicitation/create", "params": {}}))
            replies.put(json.loads(stream.readline()))
        connection.sendall(wire({"jsonrpc": "2.0", "id": request["id"],
                                 "result": {"completed": request["id"]}}))

    init = start(initialize)

    def stdin():
        yield wire({"jsonrpc": "2.0", "id": "init", "method": "initialize",
                    "params": {"capabilities": {**capabilities, "sampling": {}}}})
        assert output.read_message() == {"jsonrpc": "2.0", "id": "init", "result": {}}
        init.result(timeout=3)
        listing = start(tool)
        yield wire({"jsonrpc": "2.0", "id": "list", "method": "tools/list"})
        assert output.read_message()["result"] == {"completed": "list"}
        listing.result(timeout=3)
        start(tool)
        yield wire({"jsonrpc": "2.0", "id": "first", "method": "tools/call", "params": {"name": "sample"}})
        first = output.read_message()
        start(tool)
        yield wire({"jsonrpc": "2.0", "id": "second", "method": "tools/call", "params": {"name": "sample"}})
        second = output.read_message()
        assert first["method"] == second["method"] == "elicitation/create"
        assert first["id"] != second["id"]
        yield wire({"jsonrpc": "2.0", "id": second["id"], **reply})
        assert output.read_message()["id"] == "second"
        yield wire({"jsonrpc": "2.0", "id": second["id"], "result": {"action": "accept"}})
        yield wire({"jsonrpc": "2.0", "id": first["id"], **reply})
        assert output.read_message()["id"] == "first"

    relay.run(stdin())

    outbound = [requests.get_nowait() for _ in range(3)]
    assert [request["method"] for request in outbound] == ["tools/list", "tools/call", "tools/call"]
    for request in outbound:
        assert request["params"]["broker_client_capabilities"] == capabilities
        assert request["params"]["profile"] == "test"
        assert request["params"]["broker_session_id"] == "session"
        assert request["params"]["broker_client_cwd"] == os.getcwd()
    assert [replies.get_nowait() for _ in range(2)] == [
        {"jsonrpc": "2.0", "id": "approval-second", **reply},
        {"jsonrpc": "2.0", "id": "approval-first", **reply},
    ]
    assert relay._pending == {}
    assert relay._eof is True
    assert output.messages.empty()


def test_eof_notifies_pending_call_and_waits_for_its_final_response(broker_peer):
    path, start = broker_peer
    output = HostOutput()
    relay = ClientRelay(ClientShim(path), output)
    relay.capabilities = {"elicitation": {}}
    replies = []

    def serve(connection, stream):
        request = json.loads(stream.readline())
        # Malformed params must reach the broker unchanged for validation.
        assert request["params"] == []
        connection.sendall(wire({"jsonrpc": "2.0", "id": "approval", "method": "elicitation/create"}))
        replies.append(json.loads(stream.readline()))
        connection.sendall(wire({"jsonrpc": "2.0", "id": "call", "error": replies[0]["error"]}))

    start(serve)

    def stdin():
        yield wire({"jsonrpc": "2.0", "id": "call", "method": "tools/call", "params": []})
        assert output.read_message()["id"] == "approval"
        assert set(relay._pending) == {"approval"}

    relay.run(stdin())
    assert replies == [{"jsonrpc": "2.0", "id": "approval", "error": {
        "code": -32000, "message": "Host input closed during elicitation"}}]
    assert output.read_message() == {"jsonrpc": "2.0", "id": "call", "error": replies[0]["error"]}
    assert relay._pending == {}
    assert relay._eof is True


def test_prompt_after_eof_is_refused_without_writing_it_to_host():
    left, right = socket.socketpair()
    output = BytesIO()
    relay = ClientRelay(ClientShim(Path("unused.sock")), output)
    relay.run(BytesIO())
    result = {"jsonrpc": "2.0", "id": "call", "result": {"cancelled": True}}
    with left, right:
        left.settimeout(3)
        right.settimeout(3)
        right.sendall(wire({"id": "late", "method": "elicitation/create"}) + wire(result))
        relay._receive(left, "call")
        assert json.loads(right.recv(4096)) == {"jsonrpc": "2.0", "id": "late", "error": {
            "code": -32000, "message": "Host input closed during elicitation"}}
    assert json.loads(output.getvalue()) == result
    assert relay._pending == {}


@pytest.mark.parametrize("request_id", [None, 1, [], "stale"])
def test_unmatched_reply_cannot_consume_another_pending_approval(request_id):
    left, right = socket.socketpair()
    relay = ClientRelay(ClientShim(Path("unused.sock")), BytesIO())
    with left, right:
        relay._pending["waiting"] = (left, None)
        relay._reply({"id": request_id, "result": {"action": "accept"}})
        assert relay._pending == {"waiting": (left, None)}
        right.setblocking(False)
        with pytest.raises(BlockingIOError):
            right.recv(4096)
        assert relay.stdout.getvalue() == b""


@pytest.mark.error_simulation
def test_closed_socket_discards_late_reply_and_eof_notification(caplog):
    left, right = socket.socketpair()
    relay = ClientRelay(ClientShim(Path("unused.sock")), BytesIO())
    with left, right, caplog.at_level(logging.DEBUG, logger="mcp_broker.client_relay"):
        left.close()
        relay._pending["late"] = (left, None)
        relay._reply({"id": "late", "result": {"action": "accept"}})
        assert relay._pending == {}
        assert "Discarded reply for a closed broker call" in caplog.messages
        relay._send_closed(left, "late")
        assert "Broker call closed before host EOF notification" in caplog.messages
        assert relay.stdout.getvalue() == b""


def test_completed_call_removes_only_its_own_pending_prompts(broker_peer):
    path, start = broker_peer
    output = BytesIO()
    relay = ClientRelay(ClientShim(path), output)
    final = {"jsonrpc": "2.0", "id": "call", "result": {"cancelled": True}}

    def serve(connection, stream):
        assert json.loads(stream.readline())["id"] == "call"
        connection.sendall(wire({"id": "abandoned", "method": "elicitation/create"}) + wire(final))

    start(serve)
    left, right = socket.socketpair()
    with left, right:
        relay._pending["other-call"] = (left, None)
        relay._exchange({"jsonrpc": "2.0", "id": "call", "method": "tools/call"})
        assert relay._pending == {"other-call": (left, None)}
    messages = [json.loads(line) for line in output.getvalue().splitlines()]
    assert messages[0]["id"] == "abandoned"
    assert messages[1] == final


@pytest.mark.parametrize("response", [
    {"jsonrpc": "2.0", "id": "call", "method": "unknown", "result": {}},
    {"jsonrpc": "2.0", "id": "call", "result": {}, "error": {}},
    {"jsonrpc": "2.0", "id": "call"},
    {"jsonrpc": "2.0", "id": 3, "method": "elicitation/create"},
])
def test_receive_rejects_malformed_response_without_host_output(response):
    left, right = socket.socketpair()
    output = BytesIO()
    relay = ClientRelay(ClientShim(Path("unused.sock")), output)
    with left, right:
        left.settimeout(3)
        right.sendall(wire(response))
        with pytest.raises(ClientShimError, match="^Broker returned an invalid response$"):
            relay._receive(left, "call")
    assert relay._pending == {}
    assert output.getvalue() == b""


def test_eof_after_an_unterminated_frame_is_not_a_frame() -> None:
    # The peer closed after writing a frame's bytes but before its newline.
    # Handing the tail on would write it to stdout with no newline, so the
    # next answer lands on the same line. An unterminated tail is no frame.
    from mcp_broker.client_relay import _read_frame

    peer = FiniteConnection(b'{"jsonrpc":"2.0","id":"call","result":{}}')

    frame, rest = _read_frame(peer, 1024, None, b"")

    assert (frame, rest) == (b"", b"")


def test_a_partial_buffer_is_completed_by_the_next_read() -> None:
    # The bytes already held are part of the frame: a buffer from an earlier
    # read is carried forward, not replaced by whatever the socket returned.
    from mcp_broker.client_relay import _read_frame

    peer = FiniteConnection(b':1}\nrest')

    frame, rest = _read_frame(peer, 1024, None, b'{"a"')

    assert (frame, rest) == (b'{"a":1}\n', b"rest")


def test_an_eof_at_a_buffer_exactly_at_the_limit_is_not_a_refusal() -> None:
    # A buffer that has reached the limit with no newline yet is not an
    # oversized frame: only the completed frame is measured against the limit,
    # and a peer that closes first leaves a truncated tail, which is no frame.
    from mcp_broker.client_relay import _read_frame

    peer = FiniteConnection(b"")

    assert _read_frame(peer, 4, None, b"abcd") == (b"", b"")


def test_a_deadline_that_has_not_expired_still_reads() -> None:
    # Any deadline still in the future reads; a tenth of a second left is not
    # an expired one.
    from mcp_broker.client_relay import _read_frame

    peer = FiniteConnection(b"line\n")

    frame, rest = _read_frame(peer, 1024, time.monotonic() + 0.5, b"")

    assert (frame, rest) == (b"line\n", b"")


def test_a_frame_nested_past_the_interpreter_depth_decodes_as_empty() -> None:
    """A depth past the decoder's limit raises RecursionError, not ValueError,
    and the relay must treat it as a body it cannot route, not exit."""
    deep = b"[" * 10000 + b"]" * 10000

    assert _decode(deep) == {}


@pytest.mark.parametrize("payload", [b"invalid", b"\xff", b"[]", b"null"])
def test_decode_malformed_or_non_object_input_cannot_route_a_reply(payload):
    assert _decode(payload) == {}


def test_completed_distinguishes_pending_success_and_failure():
    future = NonblockingFuture()
    assert _completed(future) is False
    future.set_result("response written")
    assert _completed(future) is True
    assert future.result() == "response written"
    failed = Future()
    failed.set_exception(RuntimeError("output failed"))
    with pytest.raises(RuntimeError, match="^output failed$"):
        _completed(failed)


@pytest.mark.parametrize("params,initial_response", [
    ({}, {"result": {}}),
    ([], {"result": {}}),
    ({"capabilities": []}, {"result": {}}),
    ({"capabilities": {"elicitation": True}}, {"result": {}}),
    ({"capabilities": {"elicitation": {}}}, {"error": {"code": -32602, "message": "Invalid initialize"}}),
])
def test_unnegotiated_hosts_use_plain_forwarding_and_suppress_notifications(broker_peer, params, initial_response):
    path, start = broker_peer
    output = BytesIO()
    relay = ClientRelay(ClientShim(path, session_id="session"), output)
    requests = Queue()

    def serve(connection, stream):
        request = json.loads(stream.readline())
        requests.put(request)
        response = initial_response if request.get("method") == "initialize" else {"result": {}}
        connection.sendall(wire({"jsonrpc": "2.0", "id": request.get("id"), **response}))

    for _ in range(3):
        start(serve)
    relay.run(BytesIO(b"".join(wire(request) for request in [
        {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": params},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": "call", "method": "tools/call", "params": {"name": "sample"}},
    ])))
    assert relay.capabilities == {}
    assert [json.loads(line) for line in output.getvalue().splitlines()] == [
        {"jsonrpc": "2.0", "id": "init", **initial_response},
        {"jsonrpc": "2.0", "id": "call", "result": {}},
    ]
    outbound = [requests.get_nowait() for _ in range(3)]
    assert [request["method"] for request in outbound] == ["initialize", "notifications/initialized", "tools/call"]
    assert "broker_client_capabilities" not in outbound[-1]["params"]
    assert outbound[-1]["params"]["broker_session_id"] == "session"


def test_unavailable_broker_returns_error_for_original_call(tmp_path):
    output = BytesIO()
    relay = ClientRelay(ClientShim(tmp_path / "missing.sock"), output)
    relay._exchange({"jsonrpc": "2.0", "id": "call", "method": "tools/call"})
    response = json.loads(output.getvalue())
    assert response["jsonrpc"] == "2.0"
    assert response["id"] == "call"
    assert response["error"]["code"] == -32000
    assert response["error"]["message"].startswith("Broker transport failed: ")
    assert "result" not in response
    assert relay._pending == {}


def test_run_keeps_unfinished_workers_so_their_failure_reaches_the_caller(monkeypatch):
    first = NonblockingFuture()
    second = NonblockingFuture()
    second.set_result(None)
    failure = RuntimeError("host output failed after the next call started")
    submitted = []

    class ScriptedExecutor:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def submit(self, function, request):
            submitted.append((function, request["id"]))
            return first if len(submitted) == 1 else second

    monkeypatch.setattr(
        "mcp_broker.client_relay.ThreadPoolExecutor", lambda **_kwargs: ScriptedExecutor()
    )
    output = BytesIO()
    shim = ClientShim(Path("unused.sock"), profile="test", session_id="session")
    relay = ClientRelay(shim, output)
    relay.capabilities = {"elicitation": {}}

    def stdin():
        yield wire({"id": "first", "method": "tools/call"})
        assert not first.done()
        yield wire({"id": "second", "method": "tools/list"})
        # The first worker was still pending when the second was submitted.
        # Executor shutdown waits for workers but does not raise their errors.
        first.set_exception(failure)

    with pytest.raises(RuntimeError) as caught:
        relay.run(stdin())

    assert caught.value is failure
    assert str(caught.value) == "host output failed after the next call started"
    assert submitted == [(relay._exchange, "first"), (relay._exchange, "second")]
    assert relay._eof is True
    assert relay._pending == {}
    assert output.getvalue() == b""


def test_run_empty_input_returns_without_forwarding():
    shim = RecordingShim(b"unused response")
    output = BytesIO()
    relay = ClientRelay(shim, output)

    assert relay.run(BytesIO()) is None

    assert shim.forwarded == []
    assert output.getvalue() == b""
    assert relay._pending == {}
    assert relay._eof is True


@pytest.mark.parametrize("method,response_body,expected", [
    ("initialize", {"result": {}}, {"elicitation": {"form": {}}}),
    ("initialize", {"error": {"code": -32602, "message": "Invalid initialize"}},
     {"elicitation": {"url": {}}}),
    ("ping", {"result": {}}, {"elicitation": {"url": {}}}),
])
def test_run_changes_capabilities_only_after_a_successful_initialize(method, response_body, expected):
    response = wire({"jsonrpc": "2.0", "id": "request", **response_body})
    shim = RecordingShim(response)
    output = BytesIO()
    relay = ClientRelay(shim, output)
    relay.capabilities = {"elicitation": {"url": {}}}
    payload = wire({"jsonrpc": "2.0", "id": "request", "method": method,
                    "params": {"capabilities": {"elicitation": {"form": {}}}}})

    assert relay.run(BytesIO(payload)) is None

    assert relay.capabilities == expected
    assert shim.forwarded == [payload]
    assert output.getvalue() == response
    assert relay._eof is True


@pytest.mark.parametrize("fields", [
    {}, {"params": {}}, {"params": {"capabilities": {}}},
    {"params": None}, {"params": {"capabilities": None}},
])
def test_run_missing_capabilities_clear_prior_negotiation_and_finish_at_eof(fields):
    response = wire({"jsonrpc": "2.0", "id": "init", "result": {}})
    shim = RecordingShim(response)
    output = BytesIO()
    relay = ClientRelay(shim, output)
    relay.capabilities = {"elicitation": {"form": {}}}
    payload = wire({"jsonrpc": "2.0", "id": "init", "method": "initialize", **fields})

    assert relay.run(BytesIO(payload)) is None

    assert relay.capabilities == {}
    assert shim.forwarded == [payload]
    assert output.getvalue() == response
    assert relay._pending == {}
    assert relay._eof is True


@pytest.mark.parametrize("payload,expected", [
    (b"", {"jsonrpc": "2.0", "id": "call", "error": {
        "code": -32000,
        "message": "Broker transport failed: Broker closed before returning a response"}}),
    (b'{"jsonrpc":"2.0","id":"wrong","result":{}}\n',
     {"jsonrpc": "2.0", "id": "call", "error": {
         "code": -32000, "message": "Broker transport failed: Broker returned an invalid response"}}),
    (b'{"jsonrpc":"2.0","id":"call","result":{}}\n',
     {"jsonrpc": "2.0", "id": "call", "result": {}}),
])
def test_exchange_finishes_or_reports_transport_failure_and_cleans_only_its_prompts(
    monkeypatch, payload, expected,
):
    peer = FiniteConnection(payload)
    other = FiniteConnection()
    real_socket = socket.socket
    transport = []
    socket_calls = []

    def open_socket(*args, **kwargs):
        socket_calls.append((args, kwargs))
        with real_socket(*args, **kwargs) as connection:
            transport.append((connection.family, connection.type, connection.proto))
        return peer

    monkeypatch.setattr("mcp_broker.client_relay.socket.socket", open_socket)
    output = BytesIO()
    shim = ClientShim(Path("broker.sock"))
    relay = ClientRelay(shim, output)
    relay._pending = {"this-call": (peer, None), "other-call": (other, None)}
    request = {"jsonrpc": "2.0", "id": "call", "method": "tools/call"}

    assert relay._exchange(request) is None

    assert socket_calls == [((socket.AF_UNIX, socket.SOCK_STREAM), {})]
    assert type(socket_calls[0][0][0]) is socket.AddressFamily
    assert type(socket_calls[0][0][1]) is socket.SocketKind
    assert transport == [(socket.AF_UNIX, socket.SOCK_STREAM, 0)]
    assert peer.addresses == [str(shim.socket_path)]
    assert peer.sent == [b'{"jsonrpc":"2.0","id":"call","method":"tools/call"}\n']
    assert peer.stream.reads == 1
    assert peer.closed
    assert relay._pending == {"other-call": (other, None)}
    assert json.loads(output.getvalue()) == expected
    assert output.getvalue().count(b"\n") == 1


def test_exchange_returns_an_exact_error_when_socket_creation_fails(monkeypatch):
    def open_socket(*_args, **_kwargs):
        raise OSError("socket unavailable")

    monkeypatch.setattr("mcp_broker.client_relay.socket.socket", open_socket)
    output = BytesIO()
    relay = ClientRelay(ClientShim(Path("unused.sock")), output)

    assert relay._exchange({"id": "call", "method": "tools/call"}) is None

    assert json.loads(output.getvalue()) == {"jsonrpc": "2.0", "id": "call", "error": {
        "code": -32000, "message": "Broker transport failed: socket unavailable"}}
    assert output.getvalue().count(b"\n") == 1
    assert relay._pending == {}


def test_exchange_bounds_every_step_when_timeout_is_configured() -> None:
    answer = b'{"jsonrpc":"2.0","id":"call","result":{}}\n'
    output = BytesIO()
    with listener_answering(answer) as (path, requests):
        relay = ClientRelay(ClientShim(path, timeout_seconds=5.0), output)
        with socket_calls(relay) as calls:
            assert relay._exchange({"jsonrpc": "2.0", "id": "call", "method": "tools/call"}) is None

    assert [call.name for call in calls] == [
        "settimeout", "connect", "settimeout", "sendall", "settimeout", "recv"]
    timeouts = [call.timeout for call in calls if call.name == "settimeout"]
    assert len(timeouts) == 3
    assert all(0 < timeout <= 5.0 for timeout in timeouts)
    assert timeouts == sorted(timeouts, reverse=True)
    # Each step ran under the budget set for it, not an earlier one.
    assert [call.timeout for call in calls if call.name != "settimeout"] == timeouts
    assert requests == [b'{"jsonrpc":"2.0","id":"call","method":"tools/call"}\n']
    assert output.getvalue() == answer


def test_a_spent_budget_at_the_relay_is_the_deadline_not_a_transport_error() -> None:
    # The shim's rule applies to this path too: a zero budget must report the
    # deadline. Without that check the connection is non-blocking, and a
    # request past the socket buffer fails as a transport error instead.
    directory = Path(tempfile.mkdtemp(prefix="relay-"))
    path = directory / "b.sock"
    blob = "a" * (4 * 1024 * 1024)
    stop = threading.Event()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)

    def hold_then_close() -> None:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        with conn:
            stop.wait(0.25)

    peer_thread = threading.Thread(target=hold_then_close, daemon=True)
    peer_thread.start()
    try:
        output = BytesIO()
        relay = ClientRelay(ClientShim(path, timeout_seconds=0.0), output)
        request = {
            "jsonrpc": "2.0", "id": "call", "method": "tools/call",
            "params": {"name": "sample", "arguments": {"blob": blob}},
        }

        assert relay._exchange(request) is None
        written = output.getvalue()
    finally:
        stop.set()
        listener.close()
        peer_thread.join(2)
        shutil.rmtree(directory, ignore_errors=True)

    assert json.loads(written) == {"jsonrpc": "2.0", "id": "call", "error": {
        "code": -32000, "message": "Broker call passed its deadline"}}
    assert written.count(b"\n") == 1


def test_a_budget_that_runs_out_inside_a_step_is_the_same_deadline_answer() -> None:
    # The peer accepts and never reads, so the send spends the whole budget.
    # The host must hear the deadline, the same answer the spent check gives,
    # not a transport failure.
    directory = Path(tempfile.mkdtemp(prefix="relay-"))
    path = directory / "b.sock"
    blob = "a" * (4 * 1024 * 1024)
    budget = 0.3
    stop = threading.Event()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)

    def hold_then_close() -> None:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        with conn:
            stop.wait(budget * 3)

    peer_thread = threading.Thread(target=hold_then_close, daemon=True)
    peer_thread.start()
    try:
        output = BytesIO()
        relay = ClientRelay(ClientShim(path, timeout_seconds=budget), output)
        request = {
            "jsonrpc": "2.0", "id": "call", "method": "tools/call",
            "params": {"name": "sample", "arguments": {"blob": blob}},
        }
        started = time.monotonic()
        assert relay._exchange(request) is None
        elapsed = time.monotonic() - started
        written = output.getvalue()
    finally:
        stop.set()
        listener.close()
        peer_thread.join(2)
        shutil.rmtree(directory, ignore_errors=True)

    assert json.loads(written) == {"jsonrpc": "2.0", "id": "call", "error": {
        "code": -32000, "message": "Broker call passed its deadline"}}
    assert written.count(b"\n") == 1
    assert elapsed < 5 * budget, "the send was not bounded by the configured budget"


def test_reply_releases_lock_before_sending_and_bounds_by_remaining_deadline() -> None:
    relay = ClientRelay(ClientShim(Path("unused.sock")), BytesIO())
    with connected_pair() as (connection, broker):
        relay._pending["approval"] = (connection, time.monotonic() + 2.5)

        with socket_calls(relay) as calls:
            relay._reply({"jsonrpc": "2.0", "id": "approval", "result": {"action": "accept"}})

        sent = received_after_close(connection, broker)

    assert [call.name for call in calls] == ["settimeout", "sendall"]
    assert all(call.lock_free for call in calls), "lock must be released before the send"
    assert calls[0].timeout is not None
    assert 0 < calls[0].timeout <= 2.5
    assert sent == b'{"jsonrpc":"2.0","id":"approval","result":{"action":"accept"}}\n'
    assert relay._pending == {}


def test_reply_discards_approval_when_call_deadline_already_expired(caplog) -> None:
    relay = ClientRelay(ClientShim(Path("unused.sock")), BytesIO())
    peer = FiniteConnection()
    relay._pending["expired"] = (peer, time.monotonic() - 0.5)  # type: ignore[assignment]

    with caplog.at_level(logging.DEBUG, logger="mcp_broker.client_relay"):
        relay._reply({"jsonrpc": "2.0", "id": "expired", "result": {"action": "accept"}})

    assert peer.timeouts == []
    assert peer.sent == []
    assert relay._pending == {}
    assert "Discarded reply for a closed broker call" in caplog.messages


def test_eof_notifications_release_lock_and_respect_remaining_deadline(caplog) -> None:
    relay = ClientRelay(ClientShim(Path("unused.sock")), BytesIO())
    with (
        connected_pair() as (live, live_broker),
        connected_pair() as (expired, expired_broker),
    ):
        relay._pending["live"] = (live, time.monotonic() + 1.5)
        relay._pending["expired"] = (expired, time.monotonic() - 0.5)

        with (
            caplog.at_level(logging.DEBUG, logger="mcp_broker.client_relay"),
            socket_calls(relay) as calls,
        ):
            relay.run(BytesIO())

        sent = received_after_close(live, live_broker)
        sent_to_expired = received_after_close(expired, expired_broker)

    # The expired call's connection is not touched at all.
    assert [(call.connection is live, call.name) for call in calls] == [
        (True, "settimeout"), (True, "sendall")]
    assert all(call.lock_free for call in calls), "lock must be released before the send"
    assert calls[0].timeout is not None
    assert 0 < calls[0].timeout <= 1.5
    assert sent.count(b"\n") == 1
    assert json.loads(sent) == {
        "jsonrpc": "2.0",
        "id": "live",
        "error": {"code": -32000, "message": "Host input closed during elicitation"},
    }
    assert sent_to_expired == b""
    assert "Broker call closed before host EOF notification" in caplog.messages

    # Prompt arriving after EOF also sends outside self._lock with the call deadline.
    with connected_pair() as (late, late_broker):
        late_broker.sendall(
            wire({"id": "late-prompt", "method": "elicitation/create"})
            + wire({"jsonrpc": "2.0", "id": "call", "result": {}})
        )
        with socket_calls(relay) as late_calls:
            relay._receive(late, "call", time.monotonic() + 2.0)
        late_sent = received_after_close(late, late_broker)

    assert [call.name for call in late_calls] == ["settimeout", "recv", "settimeout", "sendall"]
    assert all(call.lock_free for call in late_calls)
    assert all(call.timeout is not None and 0 < call.timeout <= 2.0 for call in late_calls)
    assert json.loads(late_sent) == {
        "jsonrpc": "2.0",
        "id": "late-prompt",
        "error": {"code": -32000, "message": "Host input closed during elicitation"},
    }


@pytest.mark.parametrize(
    "daemon_error",
    [
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request exceeds 64 bytes"}},
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
    ],
)
def test_multiplexed_exchange_preserves_null_id_daemon_error(daemon_error) -> None:
    payload = wire(daemon_error)
    output = BytesIO()
    with listener_answering(payload) as (path, requests):
        relay = ClientRelay(ClientShim(path), output)
        relay._exchange({"jsonrpc": "2.0", "id": "call-1", "method": "tools/call", "params": {}})

    assert [json.loads(request)["id"] for request in requests] == ["call-1"]
    assert json.loads(output.getvalue()) == daemon_error
    assert output.getvalue() == payload


@pytest.mark.parametrize(
    "invalid_response",
    [
        {"jsonrpc": "2.0", "id": None, "result": {}},
        {"jsonrpc": "2.0", "error": {"code": -32600, "message": "missing id"}},
        {"jsonrpc": "2.0", "id": "wrong", "error": {"code": -32600, "message": "wrong id"}},
        {"jsonrpc": "2.0", "id": None, "method": "foo", "error": {"code": -32600, "message": "m"}},
        {"jsonrpc": "2.0", "id": None, "result": {}, "error": {"code": -32600, "message": "both"}},
    ],
)
def test_receive_rejects_null_id_result_and_malformed_null_id_errors(invalid_response) -> None:
    peer = FiniteConnection(wire(invalid_response))
    output = BytesIO()
    relay = ClientRelay(ClientShim(Path("unused.sock")), output)
    with pytest.raises(ClientShimError, match="^Broker returned an invalid response$"):
        relay._receive(peer, "call")
    assert output.getvalue() == b""


def test_multiplexed_run_preserves_32600_for_oversized_request_against_real_daemon(
    tmp_path: Path,
) -> None:
    from mcp_broker.config import BrokerConfig, BrokerSettings, RuntimeConfig
    from mcp_broker.daemon import BrokerDaemon

    socket_path = Path("/tmp") / f"mb-relay-oversized-{uuid4().hex[:12]}.sock"
    config = BrokerConfig(
        runtime=RuntimeConfig.from_mapping({
            "root": str(tmp_path / "runtime"),
            "socket_path": str(socket_path),
        }),
        broker=BrokerSettings(socket_max_request_bytes=512),
        upstreams={},
    )
    daemon = BrokerDaemon(
        runtime_root=config.runtime.root,
        socket_path=socket_path,
        broker_config=config,
    )
    daemon.start()
    try:
        output = BytesIO()
        relay = ClientRelay(ClientShim(socket_path, session_id="session"), output)
        requests = b"".join([
            wire({
                "jsonrpc": "2.0",
                "id": "init",
                "method": "initialize",
                "params": {"capabilities": {"elicitation": {"form": {}}}},
            }),
            wire({
                "jsonrpc": "2.0",
                "id": "big-call",
                "method": "tools/call",
                "params": {"name": "sample.echo", "arguments": {"blob": "x" * 1024}},
            }),
        ])
        relay.run(BytesIO(requests))
    finally:
        daemon.stop()
        socket_path.unlink(missing_ok=True)

    messages = [json.loads(line) for line in output.getvalue().splitlines()]
    assert len(messages) == 2
    assert messages[0]["id"] == "init"
    assert messages[1] == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": "Request exceeds 512 bytes"},
    }


def test_read_frame_reassembles_fragmented_chunks_and_exact_limit_with_trailing() -> None:
    from mcp_broker.client_relay import _read_frame

    # Datagrams keep their boundaries, so each read returns exactly one
    # fragment however the two ends are scheduled.
    chunks = [b"ab"] * 20 + [b"cd\nTRAILING"]
    with connected_pair(socket.SOCK_DGRAM) as (connection, broker):
        connection.settimeout(5)
        for chunk in chunks:
            broker.send(chunk)
        with socket_calls() as calls:
            frame, rest = _read_frame(connection, 43, None, b"")
    assert frame == b"ab" * 20 + b"cd\n"
    assert len(frame) == 43
    assert rest == b"TRAILING"
    assert [call.name for call in calls] == ["recv"] * 21

    # One byte past the limit across fragmented chunks is refused.
    with connected_pair(socket.SOCK_DGRAM) as (connection, broker):
        connection.settimeout(5)
        for chunk in chunks:
            broker.send(chunk)
        with pytest.raises(ClientShimError, match="^Broker response exceeds message size limit$"):
            _read_frame(connection, 42, None, b"")


def test_read_frame_asks_for_64_kib_in_one_read() -> None:
    from mcp_broker.client_relay import _read_frame

    with connected_pair() as (connection, broker):
        # Room for everything at once, so the size asked for is the only limit.
        for end in (connection, broker):
            end.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 200_000)
            end.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 200_000)
        connection.settimeout(5)
        broker.sendall(b"x\n" + b"y" * 70_000)
        with socket_calls() as calls:
            frame, rest = _read_frame(connection, 1024, None, b"")

    assert frame == b"x\n"
    assert [call.name for call in calls] == ["recv"]
    assert len(frame) + len(rest) == 65536


def test_read_frame_returns_leading_newline_without_reading_socket() -> None:
    from mcp_broker.client_relay import _read_frame

    with connected_pair() as (connection, broker):
        connection.settimeout(5)
        broker.sendall(b"unread")
        frame, rest = _read_frame(connection, 1024, None, b"\nrest")
        assert (frame, rest) == (b"\n", b"rest")
        assert connection.recv(65536) == b"unread"


def test_read_frame_checks_expired_deadline_before_returning_buffered_frame() -> None:
    from mcp_broker.client_relay import _read_frame

    expired = time.monotonic() - 1.0
    with connected_pair() as (connection, broker):
        connection.settimeout(5)
        broker.sendall(b"unread")
        with pytest.raises(TimeoutError, match="^the broker's answer passed its deadline$"):
            _read_frame(connection, 1024, expired, b'{"jsonrpc":"2.0"}\n')
        assert connection.recv(65536) == b"unread"
