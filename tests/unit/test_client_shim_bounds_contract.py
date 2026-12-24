"""The client shim against a broker that never answers, and a malformed method.

The broker here is a real AF_UNIX listener that accepts and stays silent, the
shape a frozen daemon has from the client's side.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import socket
import tempfile
import threading
import time

import pytest

from mcp_broker.client import (
    MAX_RESPONSE_BYTES, ClientShim, ClientShimError, _inject_broker_metadata,
    _is_jsonrpc_notification, _read_response,
)

pytestmark = pytest.mark.unit

# The reader's recv size. A first part of exactly this many bytes followed by
# more makes the stream longer than one recv can return, so the read takes at
# least two recv calls and a test can get a chunk boundary without a sleep.
CHUNK = 65536


def test_a_broker_that_never_answers_fails_within_the_timeout() -> None:
    # A short directory: an AF_UNIX path has a length cap near 104 bytes.
    directory = Path(tempfile.mkdtemp(prefix="mb-"))
    path = directory / "b.sock"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen(1)
            shim = ClientShim(socket_path=path, timeout_seconds=0.2)

            with pytest.raises(ClientShimError) as raised:
                shim.forward_payload(b'{"id":1,"method":"broker/health"}\n')

        assert str(raised.value) == f"broker did not answer within 0.2 seconds: {path}"
        assert isinstance(raised.value.__cause__, TimeoutError)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_a_broker_that_trickles_an_answer_is_bounded_by_the_whole_answer() -> None:
    """A per-read timeout never fires on a peer that sends a byte at a time.

    The shim bounds the response as a whole, so the call ends at its timeout
    rather than following the trickle until the peer chooses to close.
    """
    directory = Path(tempfile.mkdtemp(prefix="mb-"))
    path = directory / "b.sock"
    trickle_seconds = 1.5
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)

    def trickle() -> None:
        connection, _ = server.accept()
        with connection:
            deadline = time.monotonic() + trickle_seconds
            while time.monotonic() < deadline:
                try:
                    connection.sendall(b" ")
                except OSError:
                    return
                time.sleep(0.02)

    thread = threading.Thread(target=trickle, daemon=True)
    thread.start()
    try:
        shim = ClientShim(socket_path=path, timeout_seconds=0.2)
        started = time.monotonic()
        with pytest.raises(ClientShimError):
            shim.forward_payload(b'{"id":1,"method":"broker/health"}\n')
        elapsed = time.monotonic() - started

        assert elapsed < trickle_seconds / 2
    finally:
        thread.join(trickle_seconds)
        server.close()
        shutil.rmtree(directory, ignore_errors=True)


def test_the_timeout_budget_covers_the_send_and_the_answer_together() -> None:
    """One timeout bounds the call, not each socket operation.

    The peer withholds both: it reads the request late, so the send blocks,
    and answers late again. A budget restarted after the send would let the
    call run for twice the documented timeout.
    """
    directory = Path(tempfile.mkdtemp(prefix="mb-"))
    path = directory / "b.sock"
    withheld = 0.6
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)

    def late_reader() -> None:
        connection, _ = server.accept()
        with connection:
            time.sleep(withheld)
            received = b""
            while b"\n" not in received:
                try:
                    chunk = connection.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                received += chunk
            time.sleep(withheld)
            try:
                connection.sendall(b'{"jsonrpc":"2.0","id":1,"result":{}}\n')
            except OSError:
                return

    thread = threading.Thread(target=late_reader, daemon=True)
    thread.start()
    try:
        shim = ClientShim(socket_path=path, timeout_seconds=1.0)
        # Larger than any socket buffer, so the send cannot finish before the
        # peer starts reading at ``withheld``.
        payload = b'"' + b"a" * (4 * 1024 * 1024) + b'"\n'
        started = time.monotonic()
        with pytest.raises(ClientShimError) as raised:
            shim.forward_payload(payload)
        elapsed = time.monotonic() - started

        assert "did not answer within 1.0 seconds" in str(raised.value)
        assert elapsed < 2 * withheld, (
            "the send and the answer each got a full timeout instead of one budget"
        )
    finally:
        thread.join(2 * withheld + 1)
        server.close()
        shutil.rmtree(directory, ignore_errors=True)


def test_a_budget_spent_before_the_send_is_the_timeout_not_a_transport_error() -> None:
    # A zero budget leaves nothing for the connect or the send. Either step
    # would turn non-blocking and fail as a transport error, so the call must
    # report the deadline it missed instead.
    directory = Path(tempfile.mkdtemp(prefix="mb-"))
    path = directory / "b.sock"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen(1)
            shim = ClientShim(socket_path=path, timeout_seconds=0.0)
            payload = b'"' + b"a" * (4 * 1024 * 1024) + b'"\n'
            with pytest.raises(ClientShimError) as raised:
                shim.forward_payload(payload)

        assert str(raised.value) == f"broker did not answer within 0.0 seconds: {path}"
        assert isinstance(raised.value.__cause__, TimeoutError)
        assert str(raised.value.__cause__) == "the broker's answer passed its deadline"
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_the_send_is_bounded_by_what_is_left_of_the_budget() -> None:
    # A peer that accepts and never reads fills the socket buffer. A send
    # left unbounded would hold the call past its timeout, so it must take
    # what is left of the budget and end there.
    directory = Path(tempfile.mkdtemp(prefix="mb-"))
    path = directory / "b.sock"
    budget = 0.3
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen(1)
            shim = ClientShim(socket_path=path, timeout_seconds=budget)
            payload = b'"' + b"a" * (4 * 1024 * 1024) + b'"\n'
            started = time.monotonic()
            with pytest.raises(ClientShimError) as raised:
                shim.forward_payload(payload)
            elapsed = time.monotonic() - started

        assert f"did not answer within {budget} seconds" in str(raised.value)
        assert elapsed < 5 * budget, (
            "the send was not bounded by what was left of the budget"
        )
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_a_shim_waits_without_a_bound_unless_given_one() -> None:
    assert ClientShim(socket_path=Path("b.sock")).timeout_seconds is None


def test_an_expired_deadline_stops_the_read_before_it_starts() -> None:
    # The deadline is checked between reads, so one that passed before the
    # first read ends the call without taking a byte off the socket.
    reader, writer = socket.socketpair()
    try:
        with pytest.raises(TimeoutError, match="^the broker's answer passed its deadline$"):
            _read_response(reader, time.monotonic() - 1)
        writer.sendall(b"late\n")
        assert reader.recv(16) == b"late\n"
    finally:
        reader.close()
        writer.close()


def test_an_answer_past_the_cap_is_refused_before_it_is_buffered() -> None:
    # A peer that is not the daemon can send an answer with no newline in it.
    # The reader refuses past the daemon's own limit rather than buffering it.
    reader, writer = socket.socketpair()

    def flood() -> None:
        block = b"x" * (1024 * 1024)
        for _ in range(MAX_RESPONSE_BYTES // len(block) + 2):
            try:
                writer.sendall(block)
            except OSError:
                # The reader refused the answer and closed its end.
                return

    sender = threading.Thread(target=flood, daemon=True)
    sender.start()
    try:
        with pytest.raises(ClientShimError) as raised:
            _read_response(reader)
        assert str(raised.value) == f"the broker's answer passed {MAX_RESPONSE_BYTES} bytes"
    finally:
        sender.join(5)
        reader.close()
        writer.close()


def test_an_answer_of_exactly_the_cap_is_the_largest_one_read() -> None:
    # The cap is refused only past it. A body of exactly MAX_RESPONSE_BYTES,
    # its newline included, is the last one that is still a response.
    reader, writer = socket.socketpair()
    body = b"x" * (MAX_RESPONSE_BYTES - 1) + b"\n"

    def send() -> None:
        try:
            writer.sendall(body)
        except OSError:
            # The reader refused it and closed its end.
            return

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        assert _read_response(reader) == body
    finally:
        sender.join(5)
        reader.close()
        writer.close()


def test_an_exact_cap_frame_with_trailing_bytes_is_accepted_without_the_tail() -> None:
    # Trailing bytes after an exact-limit newline belong to a later frame, so
    # they must neither extend the frame past the cap nor be returned.
    reader, writer = socket.socketpair()
    body = b"x" * (MAX_RESPONSE_BYTES - 1) + b"\n"

    def send() -> None:
        try:
            writer.sendall(body + b"trailing-bytes\n")
        except OSError:
            return

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        assert _read_response(reader) == body
    finally:
        sender.join(5)
        reader.close()
        writer.close()


def test_a_newline_terminated_frame_one_byte_past_the_cap_is_refused() -> None:
    reader, writer = socket.socketpair()
    body = b"x" * MAX_RESPONSE_BYTES + b"\n"

    def send() -> None:
        try:
            writer.sendall(body)
        except OSError:
            return

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        with pytest.raises(ClientShimError) as raised:
            _read_response(reader)
        assert str(raised.value) == f"the broker's answer passed {MAX_RESPONSE_BYTES} bytes"
    finally:
        sender.join(5)
        reader.close()
        writer.close()


def test_two_coalesced_complete_frames_return_only_the_first() -> None:
    # Two complete frames arriving in one recv must not be merged into one answer.
    reader, writer = socket.socketpair()
    first = b'{"jsonrpc":"2.0","id":1,"result":{"n":1}}\n'
    second = b'{"jsonrpc":"2.0","id":2,"result":{"n":2}}\n'
    try:
        writer.sendall(first + second)
        assert _read_response(reader, time.monotonic() + 2.0) == first
    finally:
        reader.close()
        writer.close()


def test_a_complete_frame_with_partial_tail_on_an_open_socket_returns_immediately() -> None:
    # A peer that sends one complete frame followed by partial bytes and keeps
    # the socket open must not stall the reader waiting for another newline or EOF.
    reader, writer = socket.socketpair()
    first = b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'
    try:
        writer.sendall(first + b'{"jsonrpc":"2.0","id":2,"part')
        assert _read_response(reader, time.monotonic() + 2.0) == first
    finally:
        reader.close()
        writer.close()


def test_a_complete_line_before_the_close_is_the_answer_and_the_tail_is_dropped() -> None:
    # Two frames and a tail arrive and the peer closes. The answer is the
    # first frame, not everything up to the last newline in the buffer.
    reader, writer = socket.socketpair()
    try:
        writer.sendall(b"first\nsecond\nthird")
        writer.close()

        assert _read_response(reader) == b"first\n"
    finally:
        reader.close()


def test_a_tail_without_a_newline_before_the_close_is_not_an_answer() -> None:
    # A peer that closes mid-frame leaves a fragment. Returning it would have
    # the relay write it with no terminator, putting the next answer on the
    # same line, so the read drops it.
    reader, writer = socket.socketpair()
    try:
        writer.sendall(b"partial")
        writer.close()

        assert _read_response(reader) == b""
    finally:
        reader.close()


def test_an_answer_split_across_reads_is_reassembled() -> None:
    # The stream is longer than one recv can return, so the answer always
    # takes at least two reads, whatever the sender's timing.
    reader, writer = socket.socketpair()
    first = b'{"id":1,' + b"x" * (CHUNK - 8)
    tail = b'"result":{}}\n'
    assert len(first) == CHUNK

    def send() -> None:
        try:
            writer.sendall(first)
            writer.sendall(tail)
        except OSError:
            return

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        assert _read_response(reader) == first + tail
    finally:
        sender.join(5)
        reader.close()
        writer.close()


def test_a_newline_that_opens_a_later_chunk_still_ends_the_line_at_the_close() -> None:
    # The peer closes without a terminator on its last chunk, and the newline
    # that ends the first line opens the next chunk. The stream is longer than
    # one recv can return, so the boundary falls inside the frame whatever the
    # timing. The chunks are bytes of one stream, so nothing may be spliced
    # between them: the answer is the line before the newline and the rest is
    # a tail.
    reader, writer = socket.socketpair()
    first = b"first" + b"x" * (CHUNK - 5)

    def send() -> None:
        try:
            writer.sendall(first)
            writer.sendall(b"\nsecond")
            writer.close()
        except OSError:
            return

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        assert _read_response(reader) == first + b"\n"
    finally:
        sender.join(5)
        reader.close()
        writer.close()


def test_two_chunks_with_no_newline_are_not_an_answer_at_the_close() -> None:
    # Two chunks that hold no newline between them are still a tail, whichever
    # byte a reader might splice between them. A join that adds a newline would
    # turn them into a frame the peer never sent and write a truncated body.
    reader, writer = socket.socketpair()
    first = b"a" * CHUNK

    def send() -> None:
        try:
            writer.sendall(first)
            writer.sendall(b"b")
            writer.close()
        except OSError:
            return

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    try:
        assert _read_response(reader) == b""
    finally:
        sender.join(5)
        reader.close()
        writer.close()


def test_an_undecodable_frame_is_forwarded_rather_than_ending_the_session() -> None:
    # The daemon answers an over-deep, over-digit, or non-UTF-8 body with -32700.
    # The shim parses every frame first, so it must hand the same frame on instead
    # of raising the decoder's own error before the daemon can answer.
    deep = b"[" * 10000 + b"]" * 10000
    huge_int = b"1" * 5000
    not_utf8 = b'"\xff"'
    for frame in (deep, huge_int, not_utf8, b"{malformed"):
        assert _inject_broker_metadata(frame, "profile", "session") == frame
        assert _is_jsonrpc_notification(frame) is False


def test_a_method_that_is_not_a_string_is_forwarded_unchanged() -> None:
    payload = b'{"jsonrpc":"2.0","id":7,"method":["tools/list"]}\n'

    assert _inject_broker_metadata(payload, "profile", "session") == payload


def test_a_deadline_with_no_time_left_is_spent() -> None:
    # Zero counts as spent: a zero timeout would make the socket non-blocking
    # and return buffered bytes after the deadline instead of reporting it.
    from mcp_broker.client import _deadline_spent

    assert _deadline_spent(0.0) is True
    assert _deadline_spent(-0.0) is True
    assert _deadline_spent(-0.001) is True
    assert _deadline_spent(0.001) is False


def test_set_budget_raises_exact_timeout_when_spent_and_sets_remaining_otherwise() -> None:
    from mcp_broker.client import _set_budget

    class RecordingSocket:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def settimeout(self, value: float) -> None:
            self.timeouts.append(value)

    sock = RecordingSocket()
    with pytest.raises(TimeoutError, match="^the broker's answer passed its deadline$"):
        _set_budget(sock, time.monotonic() - 1.0)  # type: ignore[arg-type]
    assert sock.timeouts == []

    _set_budget(sock, time.monotonic() + 2.0)  # type: ignore[arg-type]
    assert len(sock.timeouts) == 1
    assert 0 < sock.timeouts[0] <= 2.0
