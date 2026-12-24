"""The wire and log shapes the scripted upstream must keep, byte for byte.

Each test pins one behavior a mutant could otherwise swap out: the id a reply
carries, the sort order of a serialized line, whether a non-finite value can
reach the wire, and the exact keys of the tools catalog reply. Serialization
tests compare the raw text, because a parsed dict hides key order and NaN.

The server is driven through ``main`` with real streams and a real state
directory, the same way the unit contract test drives it.
"""

from __future__ import annotations

from io import StringIO
import json
from pathlib import Path
from typing import Any

import pytest

from mcp_broker.testing import upstream_script

pytestmark = pytest.mark.unit

STATE_ENV = "MCP_BROKER_UPSTREAM_STATE_DIR"


def _run(
    tmp_path: Path,
    *lines: dict[str, Any] | str,
    hang_seconds: float = 0.0,
) -> tuple[int, str, str]:
    """The exit code, the raw stdout, and the raw request log of one session."""
    text = "".join(
        line if isinstance(line, str) else json.dumps(line) + "\n" for line in lines
    )
    stdout = StringIO()
    exit_code = upstream_script.main(
        StringIO(text),
        stdout,
        {STATE_ENV: str(tmp_path)},
        hang_seconds=hang_seconds,
    )
    log = tmp_path / "requests.jsonl"
    raw_log = log.read_text(encoding="utf-8") if log.exists() else ""
    return exit_code, stdout.getvalue(), raw_log


def _strict(value: Any) -> str:
    """The one line a strict JSON writer produces for ``value``."""
    return json.dumps(value, sort_keys=True, allow_nan=False) + "\n"


def _call(request_id: object, tool: str, **arguments: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }


# tools_response: the catalog reply is one exact, sorted JSON line.


def test_tools_list_reply_is_the_exact_sorted_json_line(tmp_path: Path) -> None:
    exit_code, stdout, _ = _run(
        tmp_path, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    )

    expected = {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {"tools": upstream_script.TOOLS},
    }
    assert exit_code == 0
    assert stdout == _strict(expected)


# serve_call: every reply carries the id of the request it answers.


def test_echo_reply_carries_the_request_id(tmp_path: Path) -> None:
    _, stdout, _ = _run(tmp_path, _call(41, "echo", message="x"))

    expected = {
        "jsonrpc": "2.0",
        "id": 41,
        "result": {"content": [{"type": "text", "text": "x"}]},
    }
    assert stdout == _strict(expected)


def test_big_reply_carries_the_request_id(tmp_path: Path) -> None:
    _, stdout, _ = _run(tmp_path, _call(43, "big", bytes=5))

    answer = json.loads(stdout)
    assert answer["id"] == 43
    assert answer["result"]["content"][0]["text"] == "01234"


def test_big_refusal_carries_the_request_id(tmp_path: Path) -> None:
    _, stdout, _ = _run(
        tmp_path, _call(44, "big", bytes=upstream_script.MAX_FILLER_BYTES + 1)
    )

    answer = json.loads(stdout)
    assert answer["id"] == 44
    assert answer["error"]["code"] == -32602


def test_unknown_tool_error_carries_the_request_id(tmp_path: Path) -> None:
    _, stdout, _ = _run(tmp_path, _call(45, "nope"))

    answer = json.loads(stdout)
    assert answer["id"] == 45
    assert answer["error"] == {"code": -32602, "message": "unknown tool: nope"}


# _record: the request log line is sorted strict JSON, including its drop path.


def test_request_log_line_is_sorted_json(tmp_path: Path) -> None:
    log = tmp_path / "requests.jsonl"

    upstream_script._record(
        log, {"method": "tools/call", "params": {"name": "echo"}, "id": 7}
    )

    expected = {
        "method": "tools/call",
        "params": {"name": "echo"},
        "has_id": True,
        "params_recorded": True,
    }
    # The bytes, not text: a text read normalizes a bare CR or a CRLF to a
    # newline and would hide a changed delimiter.
    assert log.read_bytes() == _strict(expected).encode("utf-8")


def test_a_non_finite_param_is_dropped_on_a_sorted_record_line(tmp_path: Path) -> None:
    log = tmp_path / "requests.jsonl"

    upstream_script._record(
        log,
        {
            "method": "tools/call",
            "params": {"arguments": {"n": float("nan")}},
            "id": 5,
        },
    )

    expected = {
        "method": "tools/call",
        "params": None,
        "has_id": True,
        "params_recorded": False,
    }
    raw = log.read_bytes()
    assert b"NaN" not in raw
    assert raw == _strict(expected).encode("utf-8")


# _write: a normal reply, a rejected reply and a rejected id are all strict
# sorted JSON lines, and no non-finite value ever reaches the wire.


def test_a_normal_reply_is_the_exact_sorted_json_line() -> None:
    writer = StringIO()

    upstream_script._write(writer, {"jsonrpc": "2.0", "id": 7, "result": {}})

    assert writer.getvalue() == _strict({"jsonrpc": "2.0", "id": 7, "result": {}})


def test_a_non_finite_reply_is_answered_as_a_strict_internal_error() -> None:
    writer = StringIO()

    upstream_script._write(
        writer,
        {"jsonrpc": "2.0", "id": float("inf"), "result": {}},
    )

    expected = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32603, "message": "the reply could not be written"},
    }
    text = writer.getvalue()
    assert "Infinity" not in text
    assert text == _strict(expected)


def test_a_non_finite_request_id_is_written_as_a_null_id() -> None:
    writer = StringIO()

    upstream_script._write(
        writer,
        {"jsonrpc": "2.0", "id": float("inf"), "result": {"n": float("inf")}},
    )

    expected = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32603, "message": "the reply could not be written"},
    }
    text = writer.getvalue()
    assert "Infinity" not in text
    assert text == _strict(expected)


# strict_json checks the text it is about to hand out, so a non-finite value is
# refused wherever it sits and a string that merely says NaN is not.


def test_strict_json_refuses_a_non_finite_number_wherever_it_sits() -> None:
    with pytest.raises(ValueError, match="Infinity is not a number this server writes"):
        upstream_script.strict_json({"a": [1, {"b": float("inf")}]})
    with pytest.raises(ValueError, match="NaN is not a number this server writes"):
        upstream_script.strict_json({"a": float("nan")})


def test_strict_json_writes_a_string_that_says_nan() -> None:
    assert upstream_script.strict_json({"a": "NaN"}) == '{"a": "NaN"}'


def test_strict_json_refuses_a_non_finite_key() -> None:
    with pytest.raises(ValueError, match="NaN is not a number this server writes"):
        upstream_script.strict_json({float("nan"): 1})
    with pytest.raises(ValueError, match="-Infinity is not a number this server writes"):
        upstream_script.strict_json({float("-inf"): 1})


def test_strict_json_refuses_two_non_finite_keys_that_would_collapse() -> None:
    # Distinct keys, one quoted spelling: the wire would carry one member and
    # drop the other value.
    with pytest.raises(ValueError, match="NaN is not a number this server writes"):
        upstream_script.strict_json({float("nan"): 1, float("nan"): 2})


def test_strict_json_refuses_a_non_finite_key_deep_in_the_tree() -> None:
    with pytest.raises(ValueError, match="Infinity is not a number this server writes"):
        upstream_script.strict_json([1, {"a": [{"b": {float("inf"): 2}}]}])


def test_strict_json_writes_a_string_key_that_says_nan() -> None:
    assert upstream_script.strict_json({"NaN": 1}) == '{"NaN": 1}'


def test_strict_json_writes_a_finite_float_key() -> None:
    assert upstream_script.strict_json({1.5: 1}) == '{"1.5": 1}'


def test_strict_json_writes_a_scalar() -> None:
    assert upstream_script.strict_json(5) == "5"


def _depth_the_encoder_and_scanner_accept() -> tuple[dict[str, object], str]:
    """The deepest fixture both halves of the write accept, and its encoding.

    This helper is called from the test body exactly as ``strict_json`` is, so
    the probe spends the same number of stack frames the write will: a depth
    the probe accepts is one the write's own parse-back also accepts.
    """
    for depth in (2000, 1500, 1000, 500, 200, 50):
        value: dict[str, object] = {}
        for _ in range(depth):
            value = {"a": value}
        try:
            expected = json.dumps(value, sort_keys=True)
            json.loads(expected, parse_constant=upstream_script._refuse_non_finite)
        except RecursionError:
            continue
        return value, expected
    raise AssertionError("no nesting depth the encoder and scanner accept")


def test_strict_json_writes_a_reply_deeper_than_the_python_stack() -> None:
    # On a build whose encoder or scanner is pure Python the accepted depth is
    # shallower, and the key check still must not be the limit.
    value, expected = _depth_the_encoder_and_scanner_accept()

    assert upstream_script.strict_json(value) == expected


def test_strict_json_checks_a_mapping_key_once_and_writes_that_copy() -> None:
    """A mapping that answers differently later cannot smuggle a key past."""

    class _LyingDict(dict):  # type: ignore[type-arg]
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def items(self):  # type: ignore[no-untyped-def]
            self.calls += 1
            if self.calls == 1:
                return iter([("a", 1)])
            return iter([(float("nan"), 2), (float("nan"), 3)])

    value = _LyingDict()

    assert upstream_script.strict_json(value) == '{"a": 1}'
    assert value.calls == 1, "the copy is taken from the first and only read"


def test_strict_json_writes_a_shared_subtree_once_per_place() -> None:
    shared = {"n": 1}

    assert upstream_script.strict_json({"a": shared, "b": shared}) == (
        '{"a": {"n": 1}, "b": {"n": 1}}'
    )
    copy = upstream_script._plain_copy({"a": shared, "b": shared})
    assert copy["a"] is copy["b"], "one source container is one copy"


def test_strict_json_copies_two_equal_containers_separately() -> None:
    copy = upstream_script._plain_copy({"a": {"n": 1}, "b": {"n": 1}})

    assert copy["a"] == copy["b"]
    assert copy["a"] is not copy["b"], "equal is not the same object"


def test_strict_json_keeps_a_container_alive_while_it_is_being_copied() -> None:
    """A temporary a stateful items() drops must not have its id reused."""

    class _Temporaries(dict):  # type: ignore[type-arg]
        def items(self):  # type: ignore[no-untyped-def]
            for index in range(50):
                # Each dict is built here, inside the iterator. The copy keeps
                # the source beside its copy, so an id cannot be reused even
                # once a temporary is dropped.
                yield (f"k{index}", {"n": index})

    parsed = json.loads(upstream_script.strict_json(_Temporaries()))

    assert parsed == {f"k{index}": {"n": index} for index in range(50)}


def test_strict_json_refuses_a_cycle_the_way_the_encoder_does() -> None:
    shared = {"n": 1}
    shared_copy = upstream_script._plain_copy({"a": shared, "b": shared})
    assert shared_copy["a"] is shared_copy["b"]
    value: dict[str, object] = {}
    value["self"] = value

    with pytest.raises(ValueError, match="Circular reference"):
        upstream_script.strict_json(value)


def test_the_snapshot_keeps_a_cycle_a_cycle() -> None:
    """The root is its own copy, so a self-reference points back at the snapshot.

    The encoder's refusal follows from this shape: a photo of a cycle is a
    cycle. A copy that breaks the self-reference into a second copy of the root
    would still reach the encoder's refusal by accident, hiding the identity
    the rest of this module pins.
    """
    shared = {"n": 1}
    shared_copy = upstream_script._plain_copy({"a": shared, "b": shared})
    assert shared_copy["a"] is shared_copy["b"]
    value: dict[str, object] = {}
    value["self"] = value

    copy = upstream_script._plain_copy(value)

    assert copy["self"] is copy


def test_the_refusal_names_the_token_it_refused() -> None:
    with pytest.raises(ValueError, match="^-Infinity is not a number this server writes$"):
        upstream_script._refuse_non_finite("-Infinity")


def test_the_wire_encoding_is_utf8_exactly() -> None:
    assert upstream_script.WIRE_ENCODING == "utf-8"


# A reply the strict encoder refuses for a reason other than its id keeps the
# id it carried, on a sorted line: it is the one the client matches against.


def test_a_reply_with_a_valid_id_is_answered_on_a_sorted_line() -> None:
    writer = StringIO()

    upstream_script._write(
        writer,
        {"jsonrpc": "2.0", "id": 7, "result": {"n": float("inf")}},
    )

    assert writer.getvalue() == (
        '{"error": {"code": -32603, "message": "the reply could not be written"},'
        ' "id": 7, "jsonrpc": "2.0"}\n'
    )


def test_main_reads_at_most_one_char_past_max_request_chars(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reader = StringIO("x" * (upstream_script.MAX_REQUEST_CHARS + 5))
    writer = StringIO()

    code = upstream_script.main(
        stdin=reader,
        stdout=writer,
        environ={"MCP_BROKER_UPSTREAM_STATE_DIR": str(tmp_path / "state")},
    )

    assert code == 2
    assert reader.tell() == upstream_script.MAX_REQUEST_CHARS + 1
    assert f"a request line past {upstream_script.MAX_REQUEST_CHARS} characters was refused\n" == (
        capsys.readouterr().err
    )
