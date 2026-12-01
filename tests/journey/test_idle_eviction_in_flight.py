"""The idle janitor never ends a request, and no retirement strands or robs a caller."""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time

import pytest

from mcp_broker.broker import BrokerToolError
from mcp_broker.upstream_stdio import StdioUpstreamProcess
from mcp_broker.upstream_stdio import StdioUpstreamError, StdioUpstreamTimeout
from tests.support.gated_daemon import (
    KEY,
    LATER,
    block_record_removal,
    gated_daemon,
    let_go,
    record_of,
    started,
    sweep,
    wait_until_reached,
)
from tests.support.gated_mcp_server import (
    CALL_LOG,
    HOLD_REQUESTS,
    HOLD_STOP,
    REQUEST,
    STOP,
)

pytestmark = pytest.mark.journey


def _call(client: StdioUpstreamProcess) -> object:
    return client.call_tool("slow", {}, timeout_seconds=5)


def _list(client: StdioUpstreamProcess) -> object:
    return client.list_tools(timeout_seconds=5)


@pytest.mark.parametrize("request_of", (_call, _list), ids=("call", "list"))
def test_a_request_in_flight_is_not_idle_however_long_it_runs(tmp_path: Path, request_of) -> None:
    daemon = gated_daemon(tmp_path, HOLD_REQUESTS)
    client = daemon._stdio_client("ps", session_id="s1")
    assert isinstance(client, StdioUpstreamProcess)
    thread, outcome = started(lambda: request_of(client))
    try:
        wait_until_reached(tmp_path, REQUEST)
        # As if the request had been running since long before the limit.
        client.record_activity(monotonic_seconds=0.0)

        assert client.idle_seconds(now=LATER) == 0.0
        assert sweep(daemon) == []
        assert daemon._stdio_upstreams[KEY] is client
    finally:
        let_go(tmp_path, REQUEST)
        thread.join(timeout=5)

    assert not isinstance(outcome[0], Exception)
    # The idle clock starts again when the request ends.
    assert client.idle_seconds() < 5
    assert sweep(daemon) == [client]


def test_a_request_that_times_out_leaves_the_client_free_to_be_evicted(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path, HOLD_REQUESTS)
    client = daemon._stdio_client("ps", session_id="s1")
    assert isinstance(client, StdioUpstreamProcess)

    with pytest.raises(StdioUpstreamTimeout):
        client.call_tool("slow", {}, timeout_seconds=1)

    assert client.idle_seconds() < 5
    assert sweep(daemon) == [client]


def test_a_request_waiting_its_turn_counts_as_in_flight(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path)
    client = daemon._stdio_client("ps", session_id="s1")
    assert isinstance(client, StdioUpstreamProcess)
    client.record_activity(monotonic_seconds=0.0)
    pause = threading.Event()
    try:
        with client._lock:
            thread, outcome = started(lambda: _list(client))
            deadline = time.monotonic() + 5
            while client.idle_seconds(now=LATER) != 0.0 and time.monotonic() < deadline:
                pause.wait(timeout=0.01)

            assert client.idle_seconds(now=LATER) == 0.0
            assert client.pid is None
        thread.join(timeout=5)
        assert not isinstance(outcome[0], Exception)
    finally:
        client.close()


def test_handing_a_client_to_a_caller_restarts_its_idle_clock(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path)
    client = daemon._stdio_client("ps", session_id="s1")
    assert isinstance(client, StdioUpstreamProcess)
    client.record_activity(monotonic_seconds=0.0)

    assert daemon._stdio_client("ps", session_id="s1") is client

    assert client.idle_seconds() < 5
    assert daemon._reap_idle_upstreams() == []


def test_an_evicted_client_still_held_by_a_caller_cannot_start_again(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path)
    client = daemon._stdio_client("ps", session_id="s1")

    assert sweep(daemon) == [client]

    with pytest.raises(StdioUpstreamError, match="shut down"):
        client.ensure_running()
    assert client.status == "configured"


@pytest.mark.parametrize("exited", (False, True), ids=("idle", "exited"))
def test_a_call_on_a_client_evicted_after_its_lookup_goes_to_a_new_one(
    tmp_path: Path, exited: bool
) -> None:
    daemon = gated_daemon(tmp_path)
    stale = daemon._stdio_client("ps", session_id="s1")
    stale.ensure_running()
    if exited:
        process = stale._process
        assert process is not None
        process.kill()
        deadline = time.monotonic() + 5
        while stale.status != "exited" and time.monotonic() < deadline:
            time.sleep(0.01)
    assert sweep(daemon) == [stale]

    result = daemon._call_stdio_client_or_repair(
        stale,
        "ps",
        "slow",
        {"page": 2},
        5,
        reopen=lambda: daemon._stdio_client("ps", session_id="s1"),
    )

    try:
        assert result == {"content": [{"type": "text", "text": "done"}]}
        assert daemon._stdio_upstreams[KEY] is not stale
        # The new client is sent what the caller asked for, once.
        [sent] = (tmp_path / CALL_LOG).read_text(encoding="utf-8").splitlines()
        params = json.loads(sent)
        assert (params["name"], params["arguments"]) == ("slow", {"page": 2})
    finally:
        daemon._shutdown_upstreams()


def test_a_call_waiting_on_a_client_that_is_closed_is_sent_once_to_a_new_one(
    tmp_path: Path,
) -> None:
    daemon = gated_daemon(tmp_path, HOLD_REQUESTS)

    def call() -> object:
        return daemon._call_stdio_upstream("ps", "slow", {}, 5, session_id="s1")

    first, first_outcome = started(call)
    try:
        wait_until_reached(tmp_path, REQUEST)
        stale = daemon._stdio_upstreams[KEY]
        assert isinstance(stale, StdioUpstreamProcess)
        second, second_outcome = started(call)
        # Both are counted: one is on the wire and the other waits its turn.
        deadline = time.monotonic() + 5
        while stale._requests_in_flight < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert stale._requests_in_flight == 2

        daemon._shutdown_session_upstreams("s1")
    finally:
        let_go(tmp_path, REQUEST)
    first.join(timeout=10)
    second.join(timeout=10)

    try:
        # The first was sent, so it is reported and never sent again.
        assert isinstance(first_outcome[0], BrokerToolError)
        assert second_outcome == [{"content": [{"type": "text", "text": "done"}]}]
        assert daemon._stdio_upstreams[KEY] is not stale
        requests = (tmp_path / "requests.log").read_text(encoding="utf-8").split()
        assert requests.count("tools/call") == 2
    finally:
        daemon._shutdown_upstreams()


def test_a_listing_on_a_client_evicted_after_its_lookup_goes_to_a_new_one(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path)
    stale = daemon._stdio_client("ps", session_id="s1")
    assert sweep(daemon) == [stale]
    handed = [stale]

    def lookup():
        return handed.pop() if handed else daemon._stdio_client("ps", session_id="s1")

    try:
        tools = daemon._list_held_stdio_client(lookup, timeout_seconds=5)

        assert [tool["name"] for tool in tools] == ["slow"]
        assert daemon._stdio_upstreams[KEY] is not stale
    finally:
        daemon._shutdown_upstreams()


def test_a_call_with_no_way_to_reopen_reports_the_closed_client(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path)
    stale = daemon._stdio_client("ps", session_id="s1")
    assert sweep(daemon) == [stale]

    with pytest.raises(StdioUpstreamError, match="shut down"):
        daemon._call_stdio_client_or_repair(stale, "ps", "slow", {}, 5)


@pytest.mark.parametrize(
    "retire",
    (sweep, lambda daemon: daemon._shutdown_session_upstreams("s1")),
    ids=("janitor", "session-shutdown"),
)
def test_a_caller_waits_out_a_retirement_and_keeps_its_own_record(tmp_path: Path, retire) -> None:
    daemon = gated_daemon(tmp_path, HOLD_STOP)
    old = daemon._stdio_client("ps", session_id="s1")
    # A reply means the server is up and ready for the stop signal.
    old.list_tools(timeout_seconds=5)
    retirer, _ = started(lambda: retire(daemon))
    try:
        wait_until_reached(tmp_path, STOP)
        caller, handed = started(lambda: daemon._stdio_client("ps", session_id="s1"))
        caller.join(timeout=0.2)

        # The old client owns the process record until its close is over.
        assert caller.is_alive()
    finally:
        let_go(tmp_path, STOP)
    retirer.join(timeout=10)
    caller.join(timeout=5)

    new = handed[0]
    assert isinstance(new, StdioUpstreamProcess)
    try:
        assert new is not old
        assert daemon._stdio_upstreams[KEY] is new
        assert daemon._retiring_upstreams == {}
        new.list_tools(timeout_seconds=5)
        assert json.loads(record_of(daemon).read_text(encoding="utf-8"))["pid"] == new.pid
    finally:
        daemon._shutdown_upstreams()


def test_the_janitor_leaves_a_client_a_session_shutdown_is_closing(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path, HOLD_STOP)
    old = daemon._stdio_client("ps", session_id="s1")
    # A reply means the server is up and ready for the stop signal.
    old.list_tools(timeout_seconds=5)
    stopper, stopped = started(lambda: daemon._shutdown_session_upstreams("s1"))
    try:
        wait_until_reached(tmp_path, STOP)
        janitor, swept = started(lambda: sweep(daemon))
        janitor.join(timeout=1)

        assert swept == [[]]
        assert list(daemon._retiring_upstreams) == [KEY]
    finally:
        let_go(tmp_path, STOP)
    stopper.join(timeout=10)

    assert stopped == [{"stopped_upstreams": ["ps:s1"], "remaining_broker_processes": []}]
    assert daemon._stdio_upstreams == {}
    assert daemon._retiring_upstreams == {}


def test_a_session_shutdown_during_an_eviction_waits_for_the_close(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path, HOLD_STOP)
    old = daemon._stdio_client("ps", session_id="s1")
    # A reply means the server is up and ready for the stop signal.
    old.list_tools(timeout_seconds=5)
    janitor, swept = started(lambda: sweep(daemon))
    try:
        wait_until_reached(tmp_path, STOP)
        stopper, stopped = started(lambda: daemon._shutdown_session_upstreams("s1"))
        stopper.join(timeout=0.2)

        assert stopper.is_alive()
        # The eviction still owns the key: a caller keeps waiting for it.
        assert list(daemon._retiring_upstreams) == [KEY]
    finally:
        let_go(tmp_path, STOP)
    janitor.join(timeout=10)
    stopper.join(timeout=10)

    assert not isinstance(swept[0], Exception)
    assert stopped == [{"stopped_upstreams": ["ps:s1"], "remaining_broker_processes": []}]
    assert daemon._stdio_upstreams == {}
    assert daemon._retiring_upstreams == {}


def test_an_eviction_that_fails_still_frees_the_key(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path)
    old = daemon._stdio_client("ps", session_id="s1")
    # A reply means the server is up and ready for the stop signal.
    old.list_tools(timeout_seconds=5)
    block_record_removal(daemon)

    assert sweep(daemon) == []

    # A client already closed for good is never handed out again.
    assert daemon._stdio_client("ps", session_id="s1") is not old
    assert daemon._retiring_upstreams == {}


def test_a_session_shutdown_that_fails_still_frees_the_key(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path)
    old = daemon._stdio_client("ps", session_id="s1")
    # A reply means the server is up and ready for the stop signal.
    old.list_tools(timeout_seconds=5)
    block_record_removal(daemon)

    with pytest.raises(OSError):
        daemon._shutdown_session_upstreams("s1")

    assert daemon._stdio_upstreams == {}
    assert daemon._retiring_upstreams == {}


def test_a_client_replaced_before_the_janitor_reaches_it_is_left_alone(tmp_path: Path) -> None:
    daemon = gated_daemon(tmp_path)
    old = daemon._stdio_client("ps", session_id="s1")
    daemon._stdio_upstreams.pop(KEY)
    new = daemon._stdio_client("ps", session_id="s1")

    assert daemon._retire_upstream(KEY, old, None, time.monotonic() + LATER) is None

    assert daemon._stdio_upstreams[KEY] is new
    assert daemon._retiring_upstreams == {}
