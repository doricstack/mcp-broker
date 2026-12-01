"""An upstream is initialized before the first request that needs it."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from mcp_broker.config import UpstreamConfig
from mcp_broker.upstream_stdio import StdioUpstreamProcess


pytestmark = [pytest.mark.unit]

# Notes each method it receives, and answers requests after a delay.
_UPSTREAM = """
import json, sys, time
log, delay = sys.argv[1], float(sys.argv[2])
for line in sys.stdin:
    request = json.loads(line)
    with open(log, "a") as handle:
        handle.write(request["method"] + "\\n")
    if "id" not in request:
        continue
    time.sleep(delay)
    result = {"tools": []} if request["method"] == "tools/list" else {"content": []}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


def _client(tmp_path: Path, *, strict: bool, delay: str = "0") -> StdioUpstreamProcess:
    return StdioUpstreamProcess(
        UpstreamConfig(
            name="fake",
            command=sys.executable,
            args=["-c", _UPSTREAM, str(tmp_path / "methods.log"), delay],
            strict_initialization=strict,
        ),
        runtime_state_dir=tmp_path / "state",
    )


def _received(tmp_path: Path) -> list[str]:
    return (tmp_path / "methods.log").read_text(encoding="utf-8").splitlines()


def test_a_strict_upstream_is_initialized_before_its_first_tool_call(tmp_path: Path) -> None:
    client = _client(tmp_path, strict=True)
    try:
        assert client.call_tool("fake.echo", {}, timeout_seconds=10) == {"content": []}
    finally:
        client.stop()

    assert _received(tmp_path) == ["initialize", "notifications/initialized", "tools/call"]


def test_an_upstream_is_initialized_before_its_first_tool_list(tmp_path: Path) -> None:
    client = _client(tmp_path, strict=False)
    try:
        assert client.list_tools(timeout_seconds=10) == []
    finally:
        client.stop()

    assert _received(tmp_path) == ["initialize", "notifications/initialized", "tools/list"]


def test_initialization_does_not_spend_the_calls_timeout(tmp_path: Path) -> None:
    # Each answer fits the timeout, and the two together do not. A shared budget
    # would end every cold call to a slow-starting upstream.
    client = _client(tmp_path, strict=True, delay="2")
    try:
        assert client.call_tool("fake.echo", {}, timeout_seconds=3) == {"content": []}
    finally:
        client.stop()
