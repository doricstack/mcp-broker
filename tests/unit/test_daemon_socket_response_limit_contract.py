"""The daemon's answer limit, held by the writer and the client that reads it.

An answer past the limit is refused by every client, so a writer that sent one
would end the session with nothing the caller could act on. The refusal answer
names the call that asked, and a real socket pair carries it.
"""

from __future__ import annotations

import json
import socket
import threading

import pytest

from mcp_broker.client import MAX_RESPONSE_BYTES
from mcp_broker.daemon_socket import send_response
from mcp_broker.schema import DEFAULT_SOCKET_MAX_RESPONSE_BYTES

pytestmark = pytest.mark.unit


def _send_and_read(response: dict[str, object]) -> dict[str, object]:
    """Send ``response`` on a real socket pair and read one line back.

    The reader runs on its own thread: an answer larger than the socket buffer
    would otherwise block the writer with nobody draining it.
    """
    writer, reader = socket.socketpair()
    collected: list[bytes] = []
    failure: list[BaseException] = []

    def drain() -> None:
        try:
            reader.settimeout(20)
            chunks: list[bytes] = []
            while True:
                chunk = reader.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if chunk.endswith(b"\n"):
                    break
            collected.append(b"".join(chunks))
        except BaseException as exc:  # reported below, after the join
            failure.append(exc)

    draining = threading.Thread(target=drain)
    draining.start()
    try:
        send_response(writer, response)
    finally:
        # The writer closes first: a writer that raised sent nothing, and the
        # reader waiting on a live socket with no answer would sit out its own
        # timeout instead of reporting the failure.
        writer.close()
        draining.join(30)
        reader.close()
    assert not failure, failure
    assert not draining.is_alive(), "the reader never saw the end of the answer"
    (answer,) = collected
    assert answer.endswith(b"\n"), "the answer ended before its newline"
    return json.loads(answer)


def test_the_client_and_the_writer_hold_one_limit() -> None:
    assert MAX_RESPONSE_BYTES == DEFAULT_SOCKET_MAX_RESPONSE_BYTES


def test_a_refusal_whose_own_id_is_too_large_drops_the_id() -> None:
    """The refusal names the call, but the name is encoded again. An id whose
    escaped form is past the limit would make the refusal itself oversized, so
    the refusal goes out without an id rather than passing the limit."""
    # Control characters are valid in a JSON string and encode six bytes each,
    # so this id is small as UTF-8 and far past the limit once escaped.
    response = {
        "id": "\x01" * (DEFAULT_SOCKET_MAX_RESPONSE_BYTES // 5),
        "result": {"blob": "x" * (DEFAULT_SOCKET_MAX_RESPONSE_BYTES + 1)},
    }

    answer = _send_and_read(response)

    assert answer == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {
            "code": -32603,
            "message": f"the answer passed {DEFAULT_SOCKET_MAX_RESPONSE_BYTES} bytes",
        },
    }


def test_an_answer_past_the_limit_is_refused_with_an_error_naming_the_call() -> None:
    response = {
        "id": 7,
        "result": {"blob": "x" * (DEFAULT_SOCKET_MAX_RESPONSE_BYTES + 1)},
    }

    answer = _send_and_read(response)

    assert answer == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {
            "code": -32603,
            "message": f"the answer passed {DEFAULT_SOCKET_MAX_RESPONSE_BYTES} bytes",
        },
    }


def test_an_answer_at_the_limit_is_written_whole() -> None:
    """The boundary belongs to the answer that fits, not to the one past it.

    The filler is sized from the serialized form, so the answer is exactly at
    the limit. Subtracting a guess would leave it below, and a writer that
    wrongly rejected an exact-limit answer would still pass.
    """
    response: dict[str, object] = {"id": 8, "result": {"blob": ""}}
    overhead = len(json.dumps(response, sort_keys=True).encode("utf-8")) + 1
    body = "x" * (DEFAULT_SOCKET_MAX_RESPONSE_BYTES - overhead)
    response = {"id": 8, "result": {"blob": body}}
    assert (
        len(json.dumps(response, sort_keys=True).encode("utf-8")) + 1
        == DEFAULT_SOCKET_MAX_RESPONSE_BYTES
    )

    answer = _send_and_read(response)

    assert answer["result"]["blob"] == body
