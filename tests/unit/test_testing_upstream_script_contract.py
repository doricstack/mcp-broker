"""Every tool and failure shape the upstream script offers, driven in-process.

The journey test proves the same program works as a real subprocess. This one
runs its reader against real text streams so each branch is exercised without
starting a process per case.
"""

from __future__ import annotations

from io import StringIO
import json
import runpy
import os
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
from mcp_broker.testing import upstream_script

pytestmark = pytest.mark.unit


def _run(
    tmp_path: Path,
    *lines: dict[str, Any] | str,
    hang_seconds: float = 0.0,
) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
    text = "".join(line if isinstance(line, str) else json.dumps(line) + "\n" for line in lines)
    stdout = StringIO()
    exit_code = upstream_script.main(
        StringIO(text),
        stdout,
        {"MCP_BROKER_UPSTREAM_STATE_DIR": str(tmp_path)},
        hang_seconds=hang_seconds,
    )
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    log = tmp_path / "requests.jsonl"
    records = (
        [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        if log.exists()
        else []
    )
    return exit_code, responses, records


def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }


def test_a_missing_state_directory_is_refused_before_the_first_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stdout = StringIO()
    previous = os.getcwd()
    os.chdir(tmp_path)
    try:
        exit_code = upstream_script.main(
            StringIO('{"jsonrpc": "2.0", "id": 1, "method": "initialize"}\n'),
            stdout,
            {},
        )
    finally:
        os.chdir(previous)

    assert exit_code == 2, "the broker always sets this, so a missing one is a startup failure"
    assert stdout.getvalue() == ""
    assert not (tmp_path / "requests.jsonl").exists(), "nothing is written into the cwd"
    assert capsys.readouterr().err == (
        "MCP_BROKER_UPSTREAM_STATE_DIR must name the directory for requests.jsonl\n"
    )


def test_a_state_directory_several_levels_deep_is_created(tmp_path: Path) -> None:
    nested = tmp_path / "one" / "two" / "three"

    exit_code, responses, _ = _run(
        nested, {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
    )

    assert exit_code == 0
    assert nested.is_dir(), "every missing level is created, not only the last"
    assert (nested / "requests.jsonl").exists(), "the log lands in the directory that was made"
    assert responses[0]["result"]["protocolVersion"] == SUPPORTED_PROTOCOL_VERSIONS[0]


def test_initialize_names_the_protocol_and_the_server(tmp_path: Path) -> None:
    _, responses, _ = _run(tmp_path, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})

    assert responses == [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "scripted-upstream", "version": "0.0.1"},
            },
        }
    ]


def test_initialized_notification_answers_nothing_but_is_recorded(tmp_path: Path) -> None:
    exit_code, responses, records = _run(
        tmp_path, {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )

    assert exit_code == 0
    assert responses == []
    assert records == [
        {"method": "notifications/initialized", "params": None, "has_id": False, "params_recorded": True}
    ]


def test_tools_list_returns_all_five_tools(tmp_path: Path) -> None:
    _, responses, _ = _run(tmp_path, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

    assert [tool["name"] for tool in responses[0]["result"]["tools"]] == [
        "echo",
        "big",
        "hang",
        "crash",
        "garbage",
    ]


def test_echo_returns_the_message_and_records_the_call(tmp_path: Path) -> None:
    _, responses, records = _run(tmp_path, _call("echo", message="hi"))

    assert responses[0]["result"] == {"content": [{"type": "text", "text": "hi"}]}
    assert records == [
        {
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"message": "hi"}},
            "has_id": True,
            "params_recorded": True,
        }
    ]


def test_big_defaults_to_a_hundred_thousand_and_honors_the_size(tmp_path: Path) -> None:
    _, responses, _ = _run(
        tmp_path,
        _call("big"),
        _call("big", bytes=7),
        _call("big", bytes=0),
        _call("big", bytes="many"),
    )

    assert len(responses[0]["result"]["content"][0]["text"]) == 100_000
    assert responses[1]["result"]["content"][0]["text"] == "0123456"
    assert responses[2]["result"]["content"][0]["text"] == ""
    assert len(responses[3]["result"]["content"][0]["text"]) == 100_000


def test_hang_answers_nothing_and_keeps_running(tmp_path: Path) -> None:
    exit_code, responses, records = _run(tmp_path, _call("hang"), _call("echo", message="after"))

    assert exit_code == 0
    assert [response["result"]["content"][0]["text"] for response in responses] == ["after"]
    assert [record["method"] for record in records] == ["tools/call", "tools/call"]


def test_hang_holds_the_reader_for_the_configured_time(tmp_path: Path) -> None:
    started = time.monotonic()
    exit_code, responses, _ = _run(tmp_path, _call("hang"), hang_seconds=0.05)
    elapsed = time.monotonic() - started

    assert exit_code == 0
    assert responses == []
    assert elapsed >= 0.05, "the hang tool blocks instead of answering immediately"


def test_echo_without_a_message_answers_an_empty_text(tmp_path: Path) -> None:
    _, responses, _ = _run(tmp_path, _call("echo"))

    assert responses == [{"jsonrpc": "2.0", "id": 9, "result": {"content": [{"type": "text", "text": ""}]}}]
    assert len(responses) == 1


def test_crash_exits_with_the_requested_code_and_stops_reading(tmp_path: Path) -> None:
    default_code, default_responses, _ = _run(tmp_path, _call("crash"), _call("echo", message="never"))
    explicit_code, _, _ = _run(tmp_path, _call("crash", code=7))
    odd_code, _, _ = _run(tmp_path, _call("crash", code="seven"))

    assert (default_code, explicit_code, odd_code) == (1, 7, 1)
    assert default_responses == []


def test_garbage_writes_one_non_json_line(tmp_path: Path) -> None:
    stdout = StringIO()
    exit_code = upstream_script.main(
        StringIO(json.dumps(_call("garbage")) + "\n"),
        stdout,
        {"MCP_BROKER_UPSTREAM_STATE_DIR": str(tmp_path)},
    )

    assert exit_code == 0
    assert stdout.getvalue() == "not json\n"


def test_unknown_tool_answers_an_error(tmp_path: Path) -> None:
    _, responses, _ = _run(tmp_path, _call("nope"))

    assert responses == [
        {"jsonrpc": "2.0", "id": 9, "error": {"code": -32602, "message": "unknown tool: nope"}}
    ]


def test_unknown_method_answers_an_error(tmp_path: Path) -> None:
    _, responses, _ = _run(tmp_path, {"jsonrpc": "2.0", "id": 3, "method": "resources/list"})

    assert responses == [
        {
            "jsonrpc": "2.0",
            "id": 3,
            "error": {"code": -32601, "message": "unknown method: resources/list"},
        }
    ]


def test_an_unknown_notification_is_recorded_and_never_answered(tmp_path: Path) -> None:
    """A notification has no id, so an answer to it is an unsolicited extra
    response on the wire. The broker sends notifications/cancelled."""
    exit_code, responses, records = _run(
        tmp_path,
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
    )

    assert exit_code == 0
    assert responses == []
    assert [record["method"] for record in records] == ["notifications/cancelled"]


def test_a_request_accepted_by_the_broker_is_not_refused_for_its_size(tmp_path: Path) -> None:
    """The broker accepts a request up to its own socket ceiling, so the
    scripted upstream must too: a 9 MiB body is a valid call, not a refusal."""
    message = "a" * (9 * 1024 * 1024)

    exit_code, responses, _ = _run(tmp_path, _call("echo", message=message))

    assert exit_code == 0
    assert responses[0]["result"]["content"][0]["text"] == message


def test_the_ceiling_is_the_brokers_re_encoding_of_a_request_it_accepts(
    tmp_path: Path,
) -> None:
    """The broker re-encodes each request before the upstream sees it.

    ``upstream_stdio._write_request`` writes ``json.dumps(payload,
    sort_keys=True)``: ``ensure_ascii`` turns a 2-byte character into six
    ``\\uXXXX`` characters and a 4-byte one into twelve, three output
    characters per input byte, and the default separators add a space. A
    request the socket accepts can therefore arrive here at three times its
    size, and a number the broker rewrites reaches four. Both shapes below are
    the size this test names on the client side; only the non-ASCII one passes
    the plain socket ceiling on the wire.
    """
    from mcp_broker.schema import DEFAULT_SOCKET_MAX_REQUEST_BYTES

    ascii_padding = _padding_to_client_size("a")
    non_ascii_padding = _padding_to_client_size("é")
    ascii_request = _client_request(ascii_padding)
    non_ascii_request = _client_request(non_ascii_padding)
    ascii_line = _broker_line(ascii_padding)
    non_ascii_line = _broker_line(non_ascii_padding)

    assert len(ascii_request) <= DEFAULT_SOCKET_MAX_REQUEST_BYTES
    assert len(non_ascii_request) <= DEFAULT_SOCKET_MAX_REQUEST_BYTES
    assert len(ascii_line) <= DEFAULT_SOCKET_MAX_REQUEST_BYTES
    assert len(non_ascii_line) > DEFAULT_SOCKET_MAX_REQUEST_BYTES, (
        "the re-encoded request is past the socket ceiling the client obeyed"
    )
    assert len(non_ascii_line) > 2 * len(non_ascii_request)

    for line, padding in ((ascii_line, ascii_padding), (non_ascii_line, non_ascii_padding)):
        exit_code, responses, records = _run(tmp_path, line)

        assert exit_code == 0
        assert responses[0]["result"]["content"][0]["text"] == "ok"
        assert records[-1]["params"]["arguments"]["padding"] == padding


def test_a_request_padded_with_floats_is_accepted_at_the_wider_ceiling(
    tmp_path: Path,
) -> None:
    """A number is the widest re-encoding the broker can write.

    ``json.loads`` reads ``1e15`` as a float and ``json.dumps`` writes it back
    as ``1000000000000000.0``: four client characters become eighteen, and
    with the default ``", "`` separator five client bytes become twenty wire
    characters, a factor of four. The non-ASCII shape above reaches three, so
    a request at the socket ceiling can arrive here at four times its size:
    this one is 13 MiB on the client side and 52 Mi characters on the wire.
    """
    from mcp_broker.schema import DEFAULT_SOCKET_MAX_REQUEST_BYTES

    client_line, broker_line = _float_padded_request()

    exit_code, responses, records = _run(tmp_path, broker_line)

    assert exit_code == 0, "the broker accepted this request, so the script must serve it"
    assert responses[0]["result"]["content"][0]["text"] == "ok"
    assert records[-1]["params"]["arguments"]["padding"][:2] == [-1e9, 1e15]
    assert len(client_line) <= DEFAULT_SOCKET_MAX_REQUEST_BYTES
    assert len(broker_line) > 3 * DEFAULT_SOCKET_MAX_REQUEST_BYTES, (
        "the three-times ceiling refused this line"
    )
    assert len(broker_line) > 3.9 * len(client_line)
    assert len(broker_line) <= upstream_script.MAX_REQUEST_CHARS


def test_a_request_padded_with_del_is_accepted_at_the_wider_ceiling(
    tmp_path: Path,
) -> None:
    """A raw DEL is the widest re-encoding the broker can write.

    ``\x7f`` is one client byte, and ensure_ascii writes it as ``\u007f``, six
    wire characters: a factor of six. It is the widest shape that can arrive,
    because the strict ``json.loads`` refuses an unescaped character below
    0x20 and every wider escape is 6 characters over at least one byte. The
    four-times ceiling refused this line, which the broker had accepted: the
    daemon answered -32000 "upstream stdin closed" and the scripted upstream
    restarted.
    """
    from mcp_broker.schema import DEFAULT_SOCKET_MAX_REQUEST_BYTES

    client_line, broker_line = _del_padded_request()

    exit_code, responses, records = _run(tmp_path, broker_line)

    assert exit_code == 0, "the broker accepted this request, so the script must serve it"
    assert responses[0]["result"]["content"][0]["text"] == "ok"
    assert set(records[-1]["params"]["arguments"]["padding"]) == {"\x7f"}
    assert len(client_line) <= DEFAULT_SOCKET_MAX_REQUEST_BYTES
    assert len(broker_line) > 4 * DEFAULT_SOCKET_MAX_REQUEST_BYTES, (
        "the four-times ceiling refused this line"
    )
    assert len(broker_line) > 5.9 * len(client_line)
    assert len(broker_line) <= upstream_script.MAX_REQUEST_CHARS


# The client-side size both shapes are built at. It is under the broker's
# DEFAULT_SOCKET_MAX_REQUEST_BYTES, and a request of 2-byte characters at this
# size arrives at the upstream at about three times it.
CLIENT_REQUEST_BYTES = 10 * 1024 * 1024

# The measured worst case for a number: 13 MiB of float-shaped padding on the
# client side arrives at the upstream at four times that size.
FLOAT_CLIENT_REQUEST_BYTES = 13 * 1024 * 1024


def _client_request(padding: str) -> bytes:
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "scripted.echo",
            "arguments": {"message": "ok", "padding": padding},
        },
    }
    return json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _broker_line(padding: str) -> str:
    """The line the broker writes for that call, byte for byte its encoder."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"arguments": {"message": "ok", "padding": padding}, "name": "echo"},
    }
    return json.dumps(payload, sort_keys=True) + "\n"


def _padding_to_client_size(fill: str) -> str:
    overhead = len(_client_request(""))
    per_character = len(fill.encode("utf-8"))
    return fill * ((CLIENT_REQUEST_BYTES - overhead) // per_character)


def _float_padded_request() -> tuple[bytes, str]:
    """A tools/call padded with floats, as the client writes it and as the
    broker re-encodes it.

    The client text holds the number tokens as written (``1e15``, ``-1e9``);
    the broker line is that text parsed and written again by the broker's own
    ``json.dumps(payload, sort_keys=True)``, whose floats come back expanded.
    """
    head = (
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":'
        '{"name":"echo","arguments":{"message":"ok","padding":['
    )
    tail = "]}}}"
    # ``1e15,`` is five client bytes; the first value is the negative token.
    count = (FLOAT_CLIENT_REQUEST_BYTES - len(head) - len(tail) - 5) // 5
    client_text = head + "-1e9," + "1e15," * (count - 1) + "1e15" + tail
    broker_line = json.dumps(json.loads(client_text), sort_keys=True) + "\n"
    return client_text.encode("utf-8"), broker_line


# The measured worst case for a raw DEL: 11 MiB of DEL padding on the client
# side arrives at the upstream at six times that size.
DEL_CLIENT_REQUEST_BYTES = 11 * 1024 * 1024


def _del_padded_request() -> tuple[bytes, str]:
    """A tools/call padded with raw DEL, as the client writes it and as the
    broker re-encodes it.

    ``ensure_ascii=False`` on the client side keeps each DEL one byte; the
    broker's ``json.dumps(payload, sort_keys=True)`` writes each one as the
    six characters ``\\u007f``.
    """
    count = DEL_CLIENT_REQUEST_BYTES - len(_client_request(""))
    padding = "\x7f" * count
    return _client_request(padding), _broker_line(padding)


def test_the_initialize_answer_names_the_version_the_broker_supports(tmp_path: Path) -> None:
    _, responses, _ = _run(tmp_path, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})

    assert (
        responses[0]["result"]["protocolVersion"] == SUPPORTED_PROTOCOL_VERSIONS[0]
    )


def test_malformed_lines_are_skipped_and_not_recorded(tmp_path: Path) -> None:
    exit_code, responses, records = _run(tmp_path, "{not json\n", "[1, 2]\n", "4\n")

    assert exit_code == 0
    assert responses == []
    assert records == []


def test_a_request_after_a_malformed_line_is_still_answered(tmp_path: Path) -> None:
    exit_code, responses, records = _run(
        tmp_path,
        "{not json\n",
        {"jsonrpc": "2.0", "id": 2, "method": "initialize"},
        "[1, 2]\n",
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
    )

    assert exit_code == 0, "one bad line skips that line, not the rest of the stream"
    assert [response["id"] for response in responses] == [2, 3]
    assert [record["method"] for record in records] == ["initialize", "tools/list"]


def test_a_request_after_a_notification_is_still_answered(tmp_path: Path) -> None:
    exit_code, responses, _ = _run(
        tmp_path,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
    )

    assert exit_code == 0, "a notification is skipped, not the rest of the stream"
    assert [response["id"] for response in responses] == [5]


def test_an_initialized_notification_carrying_an_id_is_still_never_answered(
    tmp_path: Path,
) -> None:
    """The initialized notification is not answered even when a peer adds an id.

    An unknown method with an id answers an error, so a server that recognized
    this one only by falling through to that branch would answer a notification
    the protocol says is never answered.
    """
    exit_code, responses, records = _run(
        tmp_path, {"jsonrpc": "2.0", "id": 77, "method": "notifications/initialized"}
    )

    assert exit_code == 0
    assert responses == []
    assert records == [
        {
            "method": "notifications/initialized",
            "params": None,
            "has_id": True,
            "params_recorded": True,
        }
    ]


def test_a_request_line_exactly_at_the_ceiling_is_answered(tmp_path: Path) -> None:
    """The ceiling is the longest line accepted, not the first one refused.

    The count includes the newline, so the body is padded to one character less
    than the ceiling and the line lands on it exactly.
    """
    call = _call("echo", message="hi")
    body = json.dumps(call)
    line = body + " " * (upstream_script.MAX_REQUEST_CHARS - 1 - len(body)) + "\n"
    assert len(line) == upstream_script.MAX_REQUEST_CHARS

    exit_code, responses, records = _run(tmp_path, line)

    assert exit_code == 0
    assert responses[0]["result"]["content"][0]["text"] == "hi"
    assert records[0]["method"] == "tools/call"


def test_a_call_without_params_is_answered_as_an_unknown_tool(tmp_path: Path) -> None:
    _, responses, _ = _run(tmp_path, {"jsonrpc": "2.0", "id": 4, "method": "tools/call"})

    assert responses[0]["error"] == {"code": -32602, "message": "unknown tool: None"}


def test_filler_matches_the_requested_size_at_each_boundary() -> None:
    assert upstream_script.filler(0) == ""
    assert upstream_script.filler(-5) == ""
    assert upstream_script.filler(9) == "012345678"
    assert upstream_script.filler(10) == "0123456789"
    assert upstream_script.filler(11) == "01234567890"
    assert len(upstream_script.filler(upstream_script.MAX_FILLER_BYTES)) == (
        upstream_script.MAX_FILLER_BYTES
    )


def test_filler_refuses_a_size_past_the_ceiling() -> None:
    with pytest.raises(ValueError, match="refused"):
        upstream_script.filler(upstream_script.MAX_FILLER_BYTES + 1)
    with pytest.raises(ValueError, match="refused"):
        upstream_script.filler(10**30)


def test_big_refuses_a_size_past_the_ceiling_with_minus_32602(tmp_path: Path) -> None:
    _, responses, _ = _run(tmp_path, _call("big", bytes=10**30))

    assert responses[0]["error"] == {
        "code": -32602,
        "message": f"a filler larger than {upstream_script.MAX_FILLER_BYTES} bytes is refused",
    }


def test_a_caller_cannot_corrupt_the_tool_catalog() -> None:
    first = upstream_script._tools_response({"id": 1})
    first["result"]["tools"][0]["inputSchema"]["properties"]["message"]["type"] = "corrupted"

    second = upstream_script._tools_response({"id": 2})

    assert second["result"]["tools"][0]["inputSchema"]["properties"]["message"]["type"] == "string"
    assert upstream_script.TOOLS[0]["inputSchema"]["properties"]["message"]["type"] == "string"


def test_a_shared_subtree_is_copied_once_and_stays_shared() -> None:
    """The snapshot copies each container once, so aliasing survives the copy.

    A copy that made a fresh container per arrival would duplicate a shared
    subtree, and the duplication compounds: the deep-structure tests below build
    a chain long enough that a per-arrival copy is not merely larger, it does not
    finish.
    """
    shared = {"n": 1}
    source = {"a": shared, "b": shared}

    copied = upstream_script._plain_copy(source)

    assert copied["a"] is copied["b"]
    assert copied["a"] == {"n": 1}
    assert copied["a"] is not shared


def test_a_request_too_deep_to_write_is_still_recorded(tmp_path: Path) -> None:
    depth = 200000
    deep: Any = []
    for _ in range(depth):
        deep = [deep]
    log = tmp_path / "requests.jsonl"

    # Built here rather than parsed, because a body this deep does not parse at
    # all on 3.13; on 3.14 it parses and the log write is where it fails.
    upstream_script._record(log, {"method": "tools/list", "params": {"n": deep}})

    record = json.loads(log.read_text(encoding="utf-8"))
    assert record["method"] == "tools/list"
    assert record["has_id"] is False
    assert record["params"] is None, "a body the log cannot hold is recorded as absent"
    assert record["params_recorded"] is False


def test_a_method_too_deep_to_write_is_recorded_as_no_method(tmp_path: Path) -> None:
    deep: Any = []
    for _ in range(200000):
        deep = [deep]
    log = tmp_path / "requests.jsonl"

    upstream_script._record(log, {"method": deep, "params": {"name": "echo"}, "id": 4})

    record = json.loads(log.read_text(encoding="utf-8"))
    assert record["method"] is None, "a method that cannot be written is not a method name"
    assert record["params"] is None
    assert record["params_recorded"] is False
    assert record["has_id"] is True


def test_a_non_finite_param_is_dropped_from_the_request_log(tmp_path: Path) -> None:
    log = tmp_path / "requests.jsonl"
    payload = {"method": "tools/call", "params": {"arguments": {"n": float("nan")}}, "id": 5}

    upstream_script._record(log, payload)

    text = log.read_text(encoding="utf-8")
    assert "NaN" not in text, "NaN is not JSON; the log stays readable by a strict reader"
    record = json.loads(text)
    assert record["method"] == "tools/call", "the call the log exists to show still stands"
    assert record["params"] is None
    assert record["params_recorded"] is False, "the drop is marked, not hidden"
    assert record["has_id"] is True


def _too_deep() -> Any:
    deep: Any = []
    for _ in range(200000):
        deep = [deep]
    return deep


def test_a_tool_name_too_deep_to_print_is_described() -> None:
    writer = StringIO()
    payload = {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": _too_deep()},
    }

    exit_code = upstream_script._serve_call(payload, writer, hang_seconds=0.0)

    answer = json.loads(writer.getvalue())
    assert exit_code is None, "the server keeps serving"
    assert answer["error"] == {"code": -32602, "message": "unknown tool: <unprintable>"}


def test_a_message_too_deep_to_print_is_described() -> None:
    writer = StringIO()
    payload = {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": "echo", "arguments": {"message": _too_deep()}},
    }

    upstream_script._serve_call(payload, writer, hang_seconds=0.0)

    answer = json.loads(writer.getvalue())
    assert answer["result"] == {
        "content": [{"type": "text", "text": upstream_script.UNPRINTABLE}]
    }


def test_a_method_too_deep_to_print_is_described() -> None:
    answer = upstream_script._unknown_method_response({"id": 3, "method": _too_deep()})

    assert answer["id"] == 3
    assert answer["error"] == {
        "code": -32601,
        "message": "unknown method: <unprintable>",
    }


def test_a_reply_too_deep_to_write_becomes_an_internal_error() -> None:
    writer = StringIO()
    deep = _too_deep()

    upstream_script._write(writer, {"jsonrpc": "2.0", "id": deep, "result": {}})

    answer = json.loads(writer.getvalue())
    assert answer["id"] is None, "the id itself cannot be written, so the error carries none"
    assert answer["error"] == {
        "code": -32603,
        "message": "the reply could not be written",
    }


def test_an_unwritable_reply_answers_the_id_the_request_sent() -> None:
    """The client matches the error to its request, not to the broken reply."""
    writer = StringIO()

    upstream_script._write(
        writer,
        {"jsonrpc": "2.0", "id": "call-7", "result": {"n": float("inf")}},
    )

    answer = json.loads(writer.getvalue())
    assert answer["id"] == "call-7"
    assert answer["error"] == {
        "code": -32603,
        "message": "the reply could not be written",
    }


def test_the_main_guard_exits_with_the_scripts_code() -> None:
    saved = os.environ.pop("MCP_BROKER_UPSTREAM_STATE_DIR", None)
    try:
        with pytest.raises(SystemExit) as exit_info:
            runpy.run_path(str(upstream_script.__file__), run_name="__main__")
    finally:
        if saved is not None:
            os.environ["MCP_BROKER_UPSTREAM_STATE_DIR"] = saved

    assert exit_info.value.code == 2, "the guard raises with the script's own exit code"


def test_a_non_finite_id_does_not_reach_the_wire() -> None:
    writer = StringIO()

    upstream_script._write(
        writer, {"jsonrpc": "2.0", "id": float("inf"), "result": {}}
    )

    text = writer.getvalue()
    assert "Infinity" not in text, "Infinity is not JSON; a strict client rejects it"
    answer = json.loads(text)
    assert answer["id"] is None
    assert answer["error"] == {
        "code": -32603,
        "message": "the reply could not be written",
    }


def test_a_request_line_past_the_ceiling_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    over = "x" * (upstream_script.MAX_REQUEST_CHARS + 1) + "\n"
    exit_code, responses, records = _run(tmp_path, over)

    assert exit_code == 2
    assert responses == []
    assert records == []
    assert f"past {upstream_script.MAX_REQUEST_CHARS} characters was refused" in (
        capsys.readouterr().err
    )


def test_a_line_past_the_ceiling_is_refused_without_waiting_for_its_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The read is bounded, so the refusal does not need the line to end.

    The producer writes past the ceiling and then holds the pipe open with no
    newline and no EOF. An unbounded readline would wait there; the bounded
    one refuses and returns.
    """
    read_fd, write_fd = os.pipe()
    held_open = threading.Event()
    over = upstream_script.MAX_REQUEST_CHARS + 1

    def produce() -> None:
        try:
            remaining = over
            block = b"x" * 65536
            while remaining:
                piece = block[:remaining]
                os.write(write_fd, piece)
                remaining -= len(piece)
            held_open.wait(25)
        finally:
            os.close(write_fd)

    writer = threading.Thread(target=produce, daemon=True)
    writer.start()
    stream = os.fdopen(read_fd, "r", encoding="utf-8", newline="")
    try:
        exit_code = upstream_script.main(
            stream,
            StringIO(),
            {"MCP_BROKER_UPSTREAM_STATE_DIR": str(tmp_path)},
        )
    finally:
        held_open.set()
        stream.close()
        writer.join(5)

    assert exit_code == 2
    assert f"past {upstream_script.MAX_REQUEST_CHARS} characters was refused" in (
        capsys.readouterr().err
    )
