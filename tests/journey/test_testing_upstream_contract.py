"""The scripted upstream is a real MCP server process the broker can spawn.

Every failure the broker has to survive is producible on demand from one
catalog: a normal answer, a 100k body, a hang, a crash and a malformed line.
Nothing is patched; the broker starts a real subprocess over real pipes.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time
from typing import Any, cast

import pytest

from mcp_broker.config import UpstreamConfig
from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
from mcp_broker.upstream_stdio import (
    StdioUpstreamError,
    StdioUpstreamProcess,
    StdioUpstreamTimeout,
)

pytestmark = [
    pytest.mark.journey,
    pytest.mark.skipif(
        sys.platform == "win32",
        reason="the line reader bounds a pipe read with select(), which Windows "
        "accepts only for sockets; the scripted upstream is driven on POSIX",
    ),
]
# An upper bound on a child's exit, never asserted: only there so a starved
# scheduler cannot hang the test.
LOAD_SLACK_SECONDS = 30.0

EXPECTED_TOOLS = ["echo", "big", "hang", "crash", "garbage"]


class _LineReader:
    """Lines from a child's stdout, each one bounded by a deadline.

    The wait covers the whole line, not its first byte, so a child that flushes
    half a line and stays open cannot block the read. Bytes past the newline
    stay in the buffer for the next call, so one pipe read can never hand back
    a line and a half.
    """

    def __init__(self, stream: io.BufferedReader, seconds: float) -> None:
        self._stream = stream
        self._seconds = seconds
        self._buffer = b""

    def readline(self) -> bytes:
        deadline = time.monotonic() + self._seconds
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"the child wrote no line within {self._seconds} seconds")
            ready, _, _ = select.select([self._stream], [], [], remaining)
            if not ready:
                raise TimeoutError(f"the child wrote no line within {self._seconds} seconds")
            chunk = self._stream.read1(65536)
            if not chunk:
                line, self._buffer = self._buffer, b""
                return line
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line + b"\n"


def _write_with_deadline(stream: Any, payload: bytes, seconds: float = 10.0) -> None:
    """Write to a child's stdin, or fail when the child stops reading it.

    A large request fills the pipe, and a child that stopped reading after its
    handshake would block the test here before its timed read or cleanup ever
    runs. The write happens on its own thread so the wait is bounded.
    """
    def write() -> None:
        try:
            stream.write(payload)
            stream.flush()
        except (BrokenPipeError, ValueError):
            # The child is gone; the timed read below reports the failure.
            return

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(seconds)
    if writer.is_alive():
        raise TimeoutError(f"the child did not read its request within {seconds} seconds")


def _process(tmp_path: Path) -> StdioUpstreamProcess:
    upstream = UpstreamConfig(
        name="scripted",
        command=sys.executable,
        args=["-m", "mcp_broker.testing.upstream_script"],
        transport="stdio",
    )
    return StdioUpstreamProcess(upstream, runtime_state_dir=tmp_path)


def _text(result: dict[str, Any]) -> str:
    content = result["content"]
    assert isinstance(content, list)
    assert len(content) == 1
    block = content[0]
    assert block["type"] == "text"
    return str(block["text"])


def test_tools_list_returns_the_scripted_catalog(tmp_path: Path) -> None:
    process = _process(tmp_path)
    try:
        tools = process.list_tools(timeout_seconds=10)
    finally:
        process.stop()

    assert [tool["name"] for tool in tools] == EXPECTED_TOOLS
    assert tools[0]["inputSchema"]["required"] == ["message"]
    assert tools[1]["inputSchema"]["properties"]["bytes"]["type"] == "integer"


def test_echo_returns_the_message(tmp_path: Path) -> None:
    process = _process(tmp_path)
    try:
        result = process.call_tool(
            "echo", {"message": "hello harness"}, timeout_seconds=10
        )
    finally:
        process.stop()

    assert _text(result) == "hello harness"
    assert result == {"content": [{"type": "text", "text": "hello harness"}]}


def test_big_returns_a_hundred_thousand_bytes_by_default(tmp_path: Path) -> None:
    process = _process(tmp_path)
    try:
        result = process.call_tool("big", {}, timeout_seconds=10)
        sized = process.call_tool("big", {"bytes": 7}, timeout_seconds=10)
    finally:
        process.stop()

    assert len(_text(result)) == 100_000
    assert _text(sized) == "0123456"


def test_hang_times_out_and_the_next_call_starts_a_fresh_process(tmp_path: Path) -> None:
    process = _process(tmp_path)
    try:
        with pytest.raises(StdioUpstreamTimeout, match="upstream timed out: scripted"):
            process.call_tool("hang", {}, timeout_seconds=1)
        recovered = process.call_tool("echo", {"message": "still here"}, timeout_seconds=10)
        health = process.health_snapshot()
    finally:
        process.stop()

    assert _text(recovered) == "still here"
    assert health["restarts"] == 1
    assert health["state"] == "running"


def test_crash_exits_without_a_response(tmp_path: Path) -> None:
    process = _process(tmp_path)
    try:
        with pytest.raises(StdioUpstreamError, match="upstream exited without response: scripted"):
            process.call_tool("crash", {}, timeout_seconds=10)
    finally:
        process.stop()


def test_every_request_is_recorded_in_the_upstream_state_dir(tmp_path: Path) -> None:
    process = _process(tmp_path)
    try:
        process.list_tools(timeout_seconds=10)
        process.call_tool("echo", {"message": "one"}, timeout_seconds=10)
    finally:
        process.stop()

    log = tmp_path / "upstreams" / "scripted" / "requests.jsonl"
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [record["method"] for record in records] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    assert records[-1]["params"]["name"] == "echo"
    assert records[-1]["params"]["arguments"] == {"message": "one"}


# The depth is what trips every interpreter in the supported range: 3.13 refuses
# 10,000 levels and 3.14 accepts 100,000, so a million is the shallowest round
# depth that each of them refuses with RecursionError.
@pytest.mark.parametrize(
    "bad_params",
    [
        pytest.param(b'{"n": ' + b"9" * 5000 + b"}", id="digit-limit"),
        pytest.param(b'{"n": ' + b"[" * 1000000 + b"]" * 1000000 + b"}", id="nesting-limit"),
    ],
)
def test_a_body_the_decoder_refuses_does_not_stop_the_server(
    tmp_path: Path, bad_params: bytes
) -> None:
    state_dir = tmp_path / "state"
    environment = os.environ | {"MCP_BROKER_UPSTREAM_STATE_DIR": str(state_dir)}
    process = subprocess.Popen(
        [sys.executable, "-m", "mcp_broker.testing.upstream_script"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        reader = _LineReader(cast(io.BufferedReader, process.stdout), 10.0)
        process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
            + b"\n"
        )
        process.stdin.flush()
        assert (
            json.loads(reader.readline())["result"]["protocolVersion"]
            == SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        _write_with_deadline(
            process.stdin,
            b'{"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": '
            + bad_params
            + b"}\n",
        )
        process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}).encode()
            + b"\n"
        )
        process.stdin.flush()
        line = reader.readline()
    finally:
        process.terminate()
        try:
            process.wait(timeout=LOAD_SLACK_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=LOAD_SLACK_SECONDS)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()

    # A line the decoder refuses is skipped like a malformed one; the server
    # goes on to answer the next request rather than dying with a traceback.
    # The id is asserted because both requests would otherwise get the same
    # catalog, and the second answer would pass for the third.
    answer = json.loads(line)
    assert answer["id"] == 3
    assert [tool["name"] for tool in answer["result"]["tools"]] == EXPECTED_TOOLS


def test_the_reader_keeps_the_bytes_past_the_first_newline() -> None:
    read_end, write_end = os.pipe()
    os.write(write_end, b"one\ntwo\npart")
    os.close(write_end)
    with os.fdopen(read_end, "rb") as stream:
        reader = _LineReader(cast(io.BufferedReader, stream), 5.0)
        assert reader.readline() == b"one\n"
        assert reader.readline() == b"two\n"
        assert reader.readline() == b"part", "a last line with no newline ends at EOF"


def test_a_malformed_line_is_produced_on_demand(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    environment = os.environ | {"MCP_BROKER_UPSTREAM_STATE_DIR": str(state_dir)}
    process = subprocess.Popen(
        [sys.executable, "-m", "mcp_broker.testing.upstream_script"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        reader = _LineReader(cast(io.BufferedReader, process.stdout), 10.0)
        process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
            + b"\n"
        )
        process.stdin.flush()
        assert (
            json.loads(reader.readline())["result"]["protocolVersion"]
            == SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        process.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "garbage", "arguments": {}},
                }
            ).encode()
            + b"\n"
        )
        process.stdin.flush()
        line = reader.readline()
    finally:
        # Popen.__exit__ waits without a bound, so a child that stops reading
        # stdin would stall this test past pytest's timeout. End it here.
        process.terminate()
        try:
            process.wait(timeout=LOAD_SLACK_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=LOAD_SLACK_SECONDS)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()

    assert line == b"not json\n"
    with pytest.raises(json.JSONDecodeError):
        json.loads(line)
