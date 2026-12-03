"""A remote upstream that restarts forgets every session it issued.

It answers 404 to a request carrying a session id it does not know, and MCP
Streamable HTTP requires the client to open a new session when that happens.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
import time
from typing import Any, cast
import urllib.request

import pytest

from mcp_broker import upstream_http
from mcp_broker.config import UpstreamConfig
from mcp_broker.schema import HealthPolicy
from mcp_broker.upstream_http import (
    HttpUpstreamClient,
    HttpUpstreamError,
    HttpUpstreamTimeout,
)
from tests.support.http_upstream_server import HttpUpstreamServer
from tests.unit.test_upstream_http_contract_part01 import FakeMcpHttpServer


pytestmark = pytest.mark.unit

WAIT_SECONDS = 5
# How long the other callers are given to do what they must not do.
SETTLE_SECONDS = 0.5
CALLERS = 4
FOUND = {"content": [{"type": "text", "text": "repo result"}]}
HANDSHAKE = ["initialize", "notifications/initialized"]


def _upstream(url: str) -> UpstreamConfig:
    # Read-only and stateless: a call to it may be sent again on a new session.
    return UpstreamConfig(name="remote", command=url, transport="http", tags=("stateless",))


def _search(client: HttpUpstreamClient) -> dict[str, Any]:
    return client.call_tool("search", {}, timeout_seconds=WAIT_SECONDS)


def _methods(server: FakeMcpHttpServer | HttpUpstreamServer) -> list[str]:
    return [record["method"] for record in server.records]


def _session_headers(
    server: FakeMcpHttpServer | HttpUpstreamServer, method: str
) -> list[str | None]:
    sent = []
    for record in server.records:
        if record["method"] == method:
            headers = {name.lower(): value for name, value in record["headers"].items()}
            sent.append(headers.get("mcp-session-id"))
    return sent


def test_a_tool_call_after_a_restart_opens_a_new_session_and_succeeds() -> None:
    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        _search(client)
        server.method_statuses["tools/call"] = [404, 200]

        assert _search(client) == FOUND

    assert _methods(server) == [
        *HANDSHAKE, "tools/call", "tools/call", *HANDSHAKE, "tools/call",
    ]
    assert _session_headers(server, "initialize") == [None, None]
    assert _session_headers(server, "tools/call") == ["session-1", "session-1", "session-2"]
    assert client.health_snapshot()["last_error"] is None


def test_listing_tools_after_a_restart_opens_a_new_session() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/list": [404, 200]}) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})

        tools = client.list_tools(timeout_seconds=WAIT_SECONDS)

    assert tools == [{"name": "search_repositories", "description": "Search repositories"}]
    assert _methods(server) == [*HANDSHAKE, "tools/list", *HANDSHAKE, "tools/list"]


def test_a_second_not_found_is_reported_instead_of_reinitializing_again() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [404, 404, 200]}) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})

        with pytest.raises(HttpUpstreamError, match="remote: status 404"):
            _search(client)

    assert _methods(server).count("initialize") == 2
    assert _methods(server).count("tools/call") == 2


def test_not_found_without_a_session_is_reported_at_once() -> None:
    with FakeMcpHttpServer(method_statuses={"initialize": [404, 200]}) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})

        with pytest.raises(HttpUpstreamError, match="status 404"):
            _search(client)

    assert _methods(server) == ["initialize"]


def test_a_half_finished_handshake_does_not_leave_its_session_id_behind() -> None:
    with FakeMcpHttpServer(
        method_statuses={"notifications/initialized": [404, 200]},
    ) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        with pytest.raises(HttpUpstreamError, match="status 404"):
            _search(client)

        assert _search(client) == FOUND

    assert _session_headers(server, "initialize") == [None, None]


def test_callers_that_start_together_share_one_handshake() -> None:
    with HttpUpstreamServer() as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        handshake = server.hold("initialize")
        with ThreadPoolExecutor(CALLERS) as pool:
            calls = [pool.submit(_search, client) for _ in range(CALLERS)]
            try:
                assert handshake.wait_for(1, timeout=WAIT_SECONDS)
                # The server leaves the first handshake unanswered. Every other
                # caller has this long to start one of its own, and none does.
                assert not handshake.wait_for(2, timeout=SETTLE_SECONDS)
            finally:
                handshake.release()
            results = [call.result(timeout=WAIT_SECONDS) for call in calls]

    assert results == [FOUND] * CALLERS
    assert _methods(server).count("initialize") == 1
    assert _session_headers(server, "tools/call") == ["session-1"] * CALLERS


def test_callers_that_all_find_the_session_gone_open_one_new_session() -> None:
    with HttpUpstreamServer() as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        client.list_tools(timeout_seconds=WAIT_SECONDS)
        # The server answers no caller until every caller's request is in, so
        # each of them is refused while the others still hold the old session.
        refusals = server.hold("tools/call")
        server.statuses["tools/call"] = [404] * CALLERS  # server failure: it forgot the session
        with ThreadPoolExecutor(CALLERS) as pool:
            calls = [pool.submit(_search, client) for _ in range(CALLERS)]
            try:
                assert refusals.wait_for(CALLERS, timeout=WAIT_SECONDS)
            finally:
                refusals.release()
            results = [call.result(timeout=WAIT_SECONDS) for call in calls]

    assert results == [FOUND] * CALLERS
    assert _methods(server).count("initialize") == 2
    assert _session_headers(server, "tools/call") == (
        ["session-1"] * CALLERS + ["session-2"] * CALLERS
    )


def test_a_request_already_given_a_session_is_not_held_by_a_new_handshake() -> None:
    with HttpUpstreamServer() as server:
        client = HttpUpstreamClient(
            _retrying(server.url, attempts=1, backoff_seconds=0), environ={}
        )
        client.list_tools(timeout_seconds=WAIT_SECONDS)
        with ThreadPoolExecutor(2) as pool:
            unanswered = server.hold("tools/call")
            slow = pool.submit(_search, client)
            assert unanswered.wait_for(1, timeout=WAIT_SECONDS)
            # The call is out under session-1. Another caller now finds that
            # session gone and asks for a new one, which the server leaves open.
            server.statuses["tools/list"] = [404]  # server failure: it forgot the session
            handshake = server.hold("initialize")
            renewing = pool.submit(client.list_tools, timeout_seconds=WAIT_SECONDS)
            try:
                assert handshake.wait_for(1, timeout=WAIT_SECONDS)
                # Turned away once, the call builds its request again and sends
                # it while the handshake is still open.
                server.statuses["tools/call"] = [429]  # server failure: rate limited, not taken
                unanswered.release()
                assert slow.result(timeout=WAIT_SECONDS / 2) == FOUND
            finally:
                unanswered.release()
                handshake.release()
            renewing.result(timeout=WAIT_SECONDS)

    # Both times it went out under the session it was given, never without one.
    assert _session_headers(server, "tools/call") == ["session-1", "session-1"]
    assert _session_headers(server, "tools/list") == ["session-1", "session-1", "session-2"]


def test_a_session_found_gone_while_another_caller_holds_it_is_still_dropped() -> None:
    # A write is not sent again after a 404, so it only marks the session gone.
    # At that moment another caller holds the session lock (to be handed the
    # session, or to open one); the mark must outlast that, and the failing
    # write must not wait for it.
    with HttpUpstreamServer() as server:
        upstream = UpstreamConfig(
            name="remote", command=server.url, transport="http", mutating=True
        )
        client = HttpUpstreamClient(upstream, environ={})
        client.list_tools(timeout_seconds=WAIT_SECONDS)
        with ThreadPoolExecutor(1) as pool:
            unanswered = server.hold("tools/call")
            write = pool.submit(client.call_tool, "write", {}, timeout_seconds=WAIT_SECONDS)
            assert unanswered.wait_for(1, timeout=WAIT_SECONDS)
            server.statuses["tools/call"] = [404]  # server failure: it forgot the session
            with client._session_lock:
                unanswered.release()
                with pytest.raises(HttpUpstreamError, match="session expired; not sent again"):
                    write.result(timeout=WAIT_SECONDS)

        assert client.list_tools(timeout_seconds=WAIT_SECONDS)

    assert _methods(server).count("initialize") == 2
    assert _session_headers(server, "tools/list") == ["session-1", "session-2"]


def test_a_caller_waits_no_longer_than_its_own_timeout_for_a_stuck_handshake() -> None:
    with HttpUpstreamServer() as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        # The server takes the handshake and does not answer it.
        stuck = server.hold("initialize")
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(_search, client)
            assert stuck.wait_for(1, timeout=WAIT_SECONDS)
            began = time.monotonic()
            second = pool.submit(client.call_tool, "search", {}, timeout_seconds=1)
            try:
                with pytest.raises(HttpUpstreamTimeout, match="upstream timed out: remote"):
                    second.result(timeout=WAIT_SECONDS / 2)
                waited = time.monotonic() - began
            finally:
                stuck.release()
            assert first.result(timeout=WAIT_SECONDS) == FOUND

    # The upper bound only separates "gave up" from "waited out the handshake".
    assert 1 <= waited < WAIT_SECONDS / 2


def test_not_found_from_a_server_that_issues_no_session_is_not_sent_again() -> None:
    with FakeMcpHttpServer(
        issues_sessions=False, method_statuses={"tools/call": [404, 200]},
    ) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})

        with pytest.raises(HttpUpstreamError, match="remote: status 404"):
            _search(client)

    assert _methods(server) == [*HANDSHAKE, "tools/call"]


def test_only_the_handshake_assigns_the_session_id() -> None:
    with FakeMcpHttpServer(call_session_id="stray") as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        _search(client)
        _search(client)

    assert _session_headers(server, "tools/call") == ["session-1", "session-1"]
    assert _session_headers(server, "notifications/initialized") == ["session-1"]


def test_an_empty_session_id_counts_as_no_session() -> None:
    # The server sends the session header with nothing in it.
    with HttpUpstreamServer(session_id_format="") as server:
        server.statuses["tools/call"] = [404]  # server failure: it answers not found
        client = HttpUpstreamClient(_upstream(server.url), environ={})

        with pytest.raises(HttpUpstreamError, match="remote: status 404"):
            _search(client)

    # Nothing was sent as a session, so there is none to reopen.
    assert _session_headers(server, "tools/call") == [None]
    assert _methods(server) == [*HANDSHAKE, "tools/call"]


def test_concurrent_callers_never_share_a_request_id() -> None:
    with HttpUpstreamServer() as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        _search(client)
        with ThreadPoolExecutor(CALLERS) as pool:
            calls = [pool.submit(_search, client) for _ in range(CALLERS)]
            results = [call.result(timeout=WAIT_SECONDS) for call in calls]

    assert results == [FOUND] * CALLERS
    sent = [r["payload"]["id"] for r in server.records if "id" in r["payload"]]
    # One for the handshake, one for the first call, one for each caller.
    assert sorted(sent) == list(range(CALLERS + 2))


def _timed_client(url: str, seconds_per_request: float) -> tuple[HttpUpstreamClient, list[float]]:
    """A real client whose clock advances by a set amount on every request."""
    now = [0.0]
    timeouts: list[float] = []

    def open_and_spend(request: urllib.request.Request, *, timeout: float) -> object:
        timeouts.append(timeout)
        now[0] += seconds_per_request
        return upstream_http._open(request, timeout=timeout)

    client = HttpUpstreamClient(
        _upstream(url), environ={}, open_request=open_and_spend, clock=lambda: now[0]
    )
    return client, timeouts


def test_reopening_a_session_spends_from_the_same_call_allowance() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [404, 200]}) as server:
        client, timeouts = _timed_client(server.url, 15)

        assert client.call_tool("search", {}, timeout_seconds=30) == FOUND

    # Ninety seconds in all, six requests of fifteen: the resend gets what is left.
    assert timeouts == [30, 30, 30, 30, 30, 15]


def test_a_call_that_has_spent_its_allowance_sends_nothing_more() -> None:
    with FakeMcpHttpServer() as server:
        client, timeouts = _timed_client(server.url, 100)

        with pytest.raises(HttpUpstreamTimeout, match="upstream timed out: remote"):
            client.call_tool("search", {}, timeout_seconds=30)

    assert timeouts == [30]
    assert _methods(server) == ["initialize"]


def _retrying(url: str, *, attempts: int, backoff_seconds: int) -> UpstreamConfig:
    health = HealthPolicy(
        http_retry_attempts=attempts, http_retry_backoff_seconds=backoff_seconds
    )
    return UpstreamConfig(
        name="remote", command=url, transport="http", health=health, tags=("stateless",)
    )


def test_the_allowance_leaves_room_for_every_configured_retry() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [429, 429, 429, 200]}) as server:
        timeouts: list[float] = []
        now = [0.0]

        def open_and_spend(request: urllib.request.Request, *, timeout: float) -> object:
            timeouts.append(timeout)
            now[0] += 6
            return upstream_http._open(request, timeout=timeout)

        client = HttpUpstreamClient(
            _retrying(server.url, attempts=3, backoff_seconds=0),
            environ={},
            open_request=open_and_spend,
            clock=lambda: now[0],
        )

        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND

    # Six requests of six seconds, each still under its own ten.
    assert timeouts == [10] * 6


def test_a_retry_backoff_is_cut_to_what_the_allowance_has_left() -> None:
    now = [0.0]
    timeouts: list[float] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [429, 200]}) as server:

        def open_and_spend(request: urllib.request.Request, *, timeout: float) -> object:
            timeouts.append(timeout)
            if b'"tools/call"' in cast(bytes, request.data) and now[0] == 0.0:
                now[0] = 239.5
            return upstream_http._open(request, timeout=timeout)

        client = HttpUpstreamClient(
            _retrying(server.url, attempts=1, backoff_seconds=60),
            environ={},
            open_request=open_and_spend,
            clock=lambda: now[0],
        )
        began = time.monotonic()

        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND
        waited = time.monotonic() - began

    # Half a second of the allowance was left, so neither the wait nor the
    # retried request may take longer than that.
    assert timeouts == [10, 10, 10, 0.5]
    assert waited < 15


def test_a_caller_queues_for_the_session_no_longer_than_its_allowance_has_left() -> None:
    readings = iter([0.0])
    client = HttpUpstreamClient(
        _upstream("http://127.0.0.1:9/mcp"),
        environ={},
        # The call starts at zero and finds half a second left when it queues.
        clock=lambda: next(readings, 89.5),
    )
    assert client._session_lock.acquire(blocking=False)
    try:
        began = time.monotonic()
        with pytest.raises(HttpUpstreamTimeout, match="upstream timed out: remote"):
            client.call_tool("search", {}, timeout_seconds=30)
        waited = time.monotonic() - began
    finally:
        client._session_lock.release()

    assert 0.4 <= waited < 15


@pytest.mark.parametrize("sized", [True, False], ids=["content-length", "until-close"])
def test_a_body_that_trickles_in_cannot_outlast_the_allowance(sized: bool) -> None:
    # Every piece arrives inside the one second timeout; the whole body, over
    # fifteen seconds of it, does not arrive inside the three second allowance.
    with FakeMcpHttpServer(
        call_body_pieces=40, call_body_pause_seconds=0.5, call_body_sized=sized
    ) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        began = time.monotonic()
        with pytest.raises(HttpUpstreamTimeout, match="upstream timed out: remote"):
            client.call_tool("search", {}, timeout_seconds=1)
        waited = time.monotonic() - began

    assert 2.5 <= waited < 12
    assert _methods(server) == [*HANDSHAKE, "tools/call"]
    assert client.health_snapshot()["last_error"] == "upstream timed out: remote"


@pytest.mark.parametrize("sized", [True, False], ids=["content-length", "until-close"])
def test_a_body_that_arrives_in_pieces_is_read_whole(sized: bool) -> None:
    with FakeMcpHttpServer(
        call_body_pieces=5, call_body_pause_seconds=0.05, call_body_sized=sized
    ) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})

        assert _search(client) == FOUND

    assert _methods(server) == [*HANDSHAKE, "tools/call"]
    assert client.health_snapshot()["last_error"] is None


def test_a_body_cut_short_is_refused() -> None:
    with FakeMcpHttpServer(call_body_missing_bytes=7) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        with pytest.raises(HttpUpstreamError) as refused:
            _search(client)

    message = "upstream response cut short: remote"
    assert str(refused.value) == message
    cause = refused.value.__cause__
    assert isinstance(cause, IncompleteRead)
    assert cause.expected == 7
    assert cause.partial.startswith(b'{"jsonrpc"')
    assert client.health_snapshot()["last_error"] == message
    assert _methods(server) == [*HANDSHAKE, "tools/call"]


def test_each_call_gets_a_fresh_allowance() -> None:
    with FakeMcpHttpServer() as server:
        client, timeouts = _timed_client(server.url, 40)
        client.call_tool("search", {}, timeout_seconds=30)
        del timeouts[:]

        assert client.call_tool("search", {}, timeout_seconds=30) == FOUND

    # The first call spent more than its allowance had left; the next starts over.
    assert timeouts == [30]


def test_an_allowance_spent_to_exactly_zero_sends_nothing_more() -> None:
    with FakeMcpHttpServer() as server:
        # Two handshake requests of forty-five seconds use all ninety.
        client, timeouts = _timed_client(server.url, 45)

        with pytest.raises(HttpUpstreamTimeout, match="upstream timed out: remote"):
            client.call_tool("search", {}, timeout_seconds=30)

    assert timeouts == [30, 30]
    assert _methods(server) == HANDSHAKE


def test_the_resent_request_carries_the_same_arguments() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [404, 200]}) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})

        client.call_tool("search", {"query": "repo"}, timeout_seconds=WAIT_SECONDS)

    sent = [r["payload"].get("params") for r in server.records if r["method"] == "tools/call"]
    assert sent == [{"name": "search", "arguments": {"query": "repo"}}] * 2


def test_a_server_that_issues_no_session_is_initialized_once() -> None:
    with FakeMcpHttpServer(issues_sessions=False) as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})

        assert [_search(client), _search(client)] == [FOUND, FOUND]

    assert _methods(server) == [*HANDSHAKE, "tools/call", "tools/call"]


def test_a_failed_reopening_is_not_reported_reachable_and_is_tried_again() -> None:
    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(_upstream(server.url), environ={})
        _search(client)
        server.method_statuses["tools/call"] = [404, 200]
        server.method_statuses["initialize"] = [500, 200]

        with pytest.raises(HttpUpstreamError, match="remote: status 500"):
            _search(client)
        assert client.health_snapshot()["state"] == "configured"

        assert _search(client) == FOUND

    assert client.health_snapshot()["state"] == "reachable"
    assert _methods(server) == [
        *HANDSHAKE, "tools/call", "tools/call", "initialize", *HANDSHAKE, "tools/call",
    ]
    assert _session_headers(server, "initialize") == [None, None, None]
