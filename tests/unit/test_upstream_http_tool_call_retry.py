"""When a request is sent again after a failed answer.

A tool call to a mutating upstream is only sent again after a 429: a rate
limiter turns a request away before the tool runs. A 503 or a 530 can come
from the origin after it acted (a worker timeout, a forged tunnel answer), so
neither proves the request was not taken.

A read-only upstream that is also tagged `stateless` loses nothing when a call
is sent twice, so a 503, a bad gateway (502) and any 530 are sent again there
too. A 500 is the tool's own answer and a 504 means the origin is already slow;
neither is.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import time
from typing import Any
import urllib.error
import urllib.request

import pytest

from mcp_broker import upstream_http
from mcp_broker.config import UpstreamConfig
from mcp_broker.schema import HealthPolicy
from mcp_broker.upstream_http import (
    TOOL_CALL_RETRYABLE_STATUS_CODES,
    HttpUpstreamClient,
    HttpUpstreamError,
    HttpUpstreamTimeout,
    _HttpResponse,
    _is_retryable_http_error,
    _parse_http_response_body,
)
from tests.unit.test_upstream_http_contract_part01 import FakeMcpHttpServer

pytestmark = pytest.mark.unit

FOUND = {"content": [{"type": "text", "text": "repo result"}]}
# The body a Cloudflare tunnel sends with 530 when it cannot reach the origin,
# to a client that names no format. An origin can send the same bytes.
TUNNEL_DOWN = b"error code: 1033"
ORIGIN_OWN = b"auth failed"
# What Cloudflare sends one that asks for JSON, as the broker does: RFC 9457
# problem details with its own members, built from the fields its
# error-responses reference documents for error 1033. An origin can send it too.
CLOUDFLARE_PROBLEM = {
    "type": "https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-1xxx-errors/error-1033/",
    "title": "Error 1033: Argo Tunnel error",
    "status": 530,
    "error_code": 1033,
    "error_category": "config",
    "ray_id": "8f0a1b2c3d4e5f60",
    "cloudflare_error": True,
    "retryable": True,
    "retry_after": 120,
}

Event = tuple[str, str, dict[str, object]]


def _client(
    url: str,
    *,
    mutating: bool,
    stateless: bool = False,
    attempts: int = 2,
    backoff: int = 0,
    events: list[Event] | None = None,
    clock: Any = None,
    open_request: Any = None,
) -> HttpUpstreamClient:
    health = HealthPolicy(http_retry_attempts=attempts, http_retry_backoff_seconds=backoff)
    upstream = UpstreamConfig(
        name="remote",
        command=url,
        transport="http",
        mutating=mutating,
        tags=("stateless",) if stateless else (),
        health=health,
    )
    extra: dict[str, Any] = {}
    if clock is not None:
        extra["clock"] = clock
    if open_request is not None:
        extra["open_request"] = open_request
    logger = None if events is None else (lambda *event: events.append(event))
    return HttpUpstreamClient(upstream, environ={}, event_logger=logger, **extra)


def _sent(server: FakeMcpHttpServer, method: str) -> int:
    return [record["method"] for record in server.records].count(method)


# ---- a mutating upstream ------------------------------------------------------


@pytest.mark.parametrize("status", [500, 502, 504])
def test_a_mutating_tool_call_that_may_have_acted_is_not_sent_again(status: int) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [status, 200]}) as server:
        with pytest.raises(HttpUpstreamError, match=f"remote: status {status}") as raised:
            _client(server.url, mutating=True).call_tool("write", {}, timeout_seconds=10)

        assert raised.value.status_code == status
        assert _sent(server, "tools/call") == 1


def test_a_mutating_tool_call_the_upstream_rate_limited_is_sent_again() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [429, 200]}) as server:
        assert _client(server.url, mutating=True).call_tool("write", {}, timeout_seconds=10) == FOUND

        assert _sent(server, "tools/call") == 2


def test_a_write_is_not_sent_again_after_a_503() -> None:
    # A worker timeout in front of the tool answers 503 while the tool runs on.
    events: list[Event] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [503, 200]}) as server:
        with pytest.raises(HttpUpstreamError, match="remote: status 503") as raised:
            _client(server.url, mutating=True, events=events).call_tool(
                "write", {}, timeout_seconds=10
            )

        assert raised.value.status_code == 503
        assert _sent(server, "tools/call") == 1
    assert events == []


def test_a_stateless_read_only_call_is_sent_again_after_a_503() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [503, 200]}) as server:
        client = _client(server.url, mutating=False, stateless=True)

        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND
        assert _sent(server, "tools/call") == 2


# Nothing in a 530 proves which side wrote it: an origin can send the tunnel's
# status and the tunnel's very body after it acted, so a call that may act is
# never sent again after one.
@pytest.mark.parametrize(
    "body",
    [
        TUNNEL_DOWN,
        json.dumps(CLOUDFLARE_PROBLEM).encode(),
        ORIGIN_OWN,
        b'<html><body><span class="cf-error-code">1033</span></body></html>',
        b"",
    ],
)
def test_a_write_is_never_sent_again_after_a_530_whatever_its_body_says(body: bytes) -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [530, 200]}, error_body=body) as server:
        with pytest.raises(HttpUpstreamError, match="remote: status 530") as raised:
            _client(server.url, mutating=True, events=events).call_tool(
                "write", {}, timeout_seconds=10
            )

        assert raised.value.status_code == 530
        assert _sent(server, "tools/call") == 1
    assert events == []


def test_a_530_body_cut_off_partway_is_an_upstream_error_and_proves_nothing() -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(
        method_statuses={"tools/call": [530, 200]}, error_body=ORIGIN_OWN, error_body_cut=True
    ) as server:
        with pytest.raises(HttpUpstreamError, match="remote: status 530") as raised:
            _client(server.url, mutating=True, events=events).call_tool(
                "write", {}, timeout_seconds=10
            )

        assert _sent(server, "tools/call") == 1
    assert events == []


def test_the_stateless_tag_does_not_make_a_mutating_call_safe_to_resend() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [502, 200]}) as server:
        with pytest.raises(HttpUpstreamError, match="remote: status 502"):
            _client(server.url, mutating=True, stateless=True).call_tool(
                "write", {}, timeout_seconds=10
            )

        assert _sent(server, "tools/call") == 1


# ---- a read-only upstream -----------------------------------------------------


def test_a_read_only_upstream_without_the_stateless_tag_keeps_the_strict_rule() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [502, 200]}) as server:
        with pytest.raises(HttpUpstreamError, match="remote: status 502"):
            _client(server.url, mutating=False).call_tool("search", {}, timeout_seconds=10)

        assert _sent(server, "tools/call") == 1


def test_a_stateless_read_only_call_is_sent_again_after_a_bad_gateway() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [502, 200]}) as server:
        client = _client(server.url, mutating=False, stateless=True)

        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND
        assert _sent(server, "tools/call") == 2


@pytest.mark.parametrize("status", [500, 504])
def test_a_stateless_read_only_call_is_not_sent_again_after_the_origin_answered(
    status: int,
) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [status, 200]}) as server:
        with pytest.raises(HttpUpstreamError, match=f"remote: status {status}"):
            _client(server.url, mutating=False, stateless=True).call_tool(
                "search", {}, timeout_seconds=10
            )

        assert _sent(server, "tools/call") == 1


@pytest.mark.parametrize("body", [b"", ORIGIN_OWN, TUNNEL_DOWN, json.dumps(CLOUDFLARE_PROBLEM).encode()])
def test_a_stateless_read_only_call_is_sent_again_after_any_530(
    body: bytes,
) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [530, 200]}, error_body=body) as server:
        client = _client(server.url, mutating=False, stateless=True)

        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND
        assert _sent(server, "tools/call") == 2


def test_a_read_only_call_without_the_stateless_tag_is_not_resent_after_an_origin_530() -> None:
    with FakeMcpHttpServer(
        method_statuses={"tools/call": [530, 200]}, error_body=ORIGIN_OWN
    ) as server:
        with pytest.raises(HttpUpstreamError, match="remote: status 530") as raised:
            _client(server.url, mutating=False).call_tool("search", {}, timeout_seconds=10)

        assert _sent(server, "tools/call") == 1


def test_a_bad_gateway_that_persists_ends_after_the_configured_attempts() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [502, 502, 502, 200]}) as server:
        with pytest.raises(HttpUpstreamError, match="remote: status 502") as raised:
            _client(server.url, mutating=False, stateless=True, attempts=2).call_tool(
                "search", {}, timeout_seconds=10
            )

        assert raised.value.status_code == 502
        assert _sent(server, "tools/call") == 3


def test_no_configured_retries_means_a_tunnel_outage_is_sent_once() -> None:
    with FakeMcpHttpServer(
        method_statuses={"tools/call": [530, 200]}, error_body=TUNNEL_DOWN
    ) as server:
        with pytest.raises(HttpUpstreamError, match="remote: status 530") as raised:
            _client(server.url, mutating=False, stateless=True, attempts=0).call_tool(
                "search", {}, timeout_seconds=10
            )

        assert _sent(server, "tools/call") == 1


# ---- requests that only read --------------------------------------------------


@pytest.mark.parametrize("status", [500, 502, 504, 530])
def test_a_request_that_only_reads_is_sent_again(status: int) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/list": [status, 200]}) as server:
        assert _client(server.url, mutating=True).list_tools(timeout_seconds=10)

        assert _sent(server, "tools/list") == 2


def test_the_handshake_is_sent_again_when_the_tunnel_is_down() -> None:
    with FakeMcpHttpServer(
        method_statuses={"initialize": [530, 200]}, error_body=TUNNEL_DOWN
    ) as server:
        assert _client(server.url, mutating=True).list_tools(timeout_seconds=10)

        assert _sent(server, "initialize") == 2


def test_a_session_reopened_while_the_tunnel_is_down_is_opened_again() -> None:
    with FakeMcpHttpServer(
        method_statuses={"initialize": [200, 530, 200], "tools/call": [200, 404, 200]},
        error_body=TUNNEL_DOWN,
    ) as server:
        client = _client(server.url, mutating=False, stateless=True)
        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND

        # The session expires; the reopen meets the tunnel outage and is retried.
        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND
        assert _sent(server, "initialize") == 3
        assert _sent(server, "tools/call") == 3


def test_a_tunnel_outage_on_both_sides_of_a_session_reopen_is_ridden_out() -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(
        method_statuses={"tools/call": [530, 404, 530, 200]}, error_body=TUNNEL_DOWN
    ) as server:
        client = _client(server.url, mutating=False, stateless=True, events=events)

        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND
        assert _sent(server, "initialize") == 2
        assert _sent(server, "tools/call") == 4

    # Each send after the first is on record, the reopen's with its reason.
    assert [(fields["status"], fields.get("reason")) for _, _, fields in events] == [
        (530, None),
        (404, "session_expired"),
        (530, None),
    ]


def test_a_530_answer_is_closed_once_its_body_was_looked_at() -> None:
    # The body is never read, so all of it is left unread.
    with FakeMcpHttpServer(
        method_statuses={"tools/call": [530]}, error_body=b"<html>" + b"." * 100_000
    ) as server:
        with pytest.raises(HttpUpstreamError, match="remote: status 530") as raised:
            _client(server.url, mutating=True).call_tool("write", {}, timeout_seconds=10)

    answer = raised.value.__cause__
    assert isinstance(answer, urllib.error.HTTPError)
    assert answer.code == 530
    assert answer.fp is None or answer.fp.closed


def test_a_530_body_still_arriving_is_not_waited_for() -> None:
    # The second half of the body comes a second later; nothing waits for it.
    page = b"<html>" + b"." * 200 + TUNNEL_DOWN
    with FakeMcpHttpServer(
        method_statuses={"tools/call": [530, 200]},
        error_body=page,
        error_body_pause_seconds=1.0,
    ) as server:
        began = time.monotonic()
        with pytest.raises(HttpUpstreamError, match="remote: status 530") as raised:
            _client(server.url, mutating=True).call_tool("write", {}, timeout_seconds=10)
        waited = time.monotonic() - began

        assert type(raised.value) is HttpUpstreamError
        assert _sent(server, "tools/call") == 1
        assert waited < 0.9


def test_a_session_reopen_that_runs_out_of_time_names_the_expired_session() -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [200, 404, 200]}) as server:
        # The time is gone once the upstream has turned the session away.
        client = _client(
            server.url,
            mutating=False,
            stateless=True,
            events=events,
            clock=lambda: 1_000.0 if _sent(server, "tools/call") >= 2 else 0.0,
        )
        client.call_tool("search", {}, timeout_seconds=10)

        with pytest.raises(HttpUpstreamTimeout, match="after status 404") as raised:
            client.call_tool("search", {}, timeout_seconds=10)

        assert raised.value.status_code == 404
        assert _sent(server, "initialize") == 1
        assert _sent(server, "tools/call") == 2
    # Neither the handshake nor the resend went out, so no retry is on record.
    assert events == []


@pytest.mark.parametrize(
    ("mutating", "tool"), [(True, "write"), (False, "search")], ids=["mutating", "untagged"]
)
def test_a_call_that_may_act_is_not_sent_again_after_its_session_expired(
    mutating: bool, tool: str
) -> None:
    # A 404 is the upstream's own answer, so nothing proves the call did not run.
    events: list[Event] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [200, 404, 200]}) as server:
        client = _client(server.url, mutating=mutating, events=events)
        client.call_tool(tool, {}, timeout_seconds=10)

        with pytest.raises(HttpUpstreamError, match="session expired; not sent again") as raised:
            client.call_tool(tool, {}, timeout_seconds=10)

        assert raised.value.status_code == 404
        assert _sent(server, "tools/call") == 2
        assert _sent(server, "initialize") == 1
        assert events == []
        # The next call opens a new session and goes out on it.
        assert client.call_tool(tool, {}, timeout_seconds=10) == FOUND
        assert _sent(server, "initialize") == 2
        assert _sent(server, "tools/call") == 3


def test_a_stateless_read_only_call_is_sent_again_on_a_new_session() -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [200, 404, 200]}) as server:
        client = _client(server.url, mutating=False, stateless=True, events=events)
        client.call_tool("search", {}, timeout_seconds=10)

        def counted(*event: object) -> None:
            events.append((*event, _sent(server, "tools/call")))

        client._event_logger = counted
        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND

        assert _sent(server, "initialize") == 2
        assert _sent(server, "tools/call") == 3
    # The retry is put on record once the resend has gone out.
    assert [(event[0], event[2]["reason"], event[3]) for event in events] == [
        ("upstream.retry", "session_expired", 3)
    ]


def test_a_reopened_session_whose_resend_lost_its_connection_says_so_when_time_runs_out() -> None:
    with FakeMcpHttpServer(method_statuses={"tools/list": [200, 404]}) as server:
        # The time is gone once the resend on the new session has been taken.
        client = _client(
            server.url,
            mutating=True,
            backoff=1,
            clock=lambda: 1_000.0 if _sent(server, "tools/list") >= 3 else 0.0,
        )
        client.list_tools(timeout_seconds=10)
        # The resend on the new session loses its connection.
        server.method_connections["tools/list"] = ["ok", "drop"]

        with pytest.raises(HttpUpstreamTimeout, match="after a lost connection") as raised:
            client.list_tools(timeout_seconds=10)

        assert "404" not in str(raised.value)
        assert raised.value.status_code is None
        assert raised.value.connection_lost is True
        assert _sent(server, "initialize") == 2
        assert _sent(server, "tools/list") == 3


# ---- a connection that fails -------------------------------------------------


@pytest.mark.parametrize("connection", ["drop", "reset", "garbage"])
def test_a_connection_lost_before_the_answer_is_whole_is_an_upstream_error(
    connection: str,
) -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(call_connection=connection) as server:
        client = _client(server.url, mutating=True, events=events)
        with pytest.raises(HttpUpstreamError, match="upstream connection lost: remote") as raised:
            client.call_tool("write", {}, timeout_seconds=10)

        assert type(raised.value) is HttpUpstreamError
        assert raised.value.status_code is None
        assert _sent(server, "tools/call") == 1
    assert client.health_snapshot()["last_error"] == str(raised.value)
    assert events == []


@pytest.mark.parametrize("connection", ["drop", "reset", "garbage"])
def test_a_list_whose_connection_was_lost_is_sent_again(connection: str) -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(method_connections={"tools/list": [connection]}) as server:
        client = _client(server.url, mutating=True, events=events)

        tools = client.list_tools(timeout_seconds=10)

        assert [tool["name"] for tool in tools] == ["search_repositories"]
        assert _sent(server, "tools/list") == 2
    assert events == [
        (
            "upstream.retry",
            "remote",
            {
                "method": "tools/list",
                "status": None,
                "attempt": 1,
                "attempts": 2,
                "reason": "connection_lost",
            },
        )
    ]


def test_a_stateless_read_only_call_whose_connection_was_lost_is_sent_again() -> None:
    with FakeMcpHttpServer(method_connections={"tools/call": ["reset"]}) as server:
        client = _client(server.url, mutating=False, stateless=True)

        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND
        assert _sent(server, "tools/call") == 2


def test_a_read_only_call_without_the_stateless_tag_is_not_resent_after_a_lost_connection() -> None:
    with FakeMcpHttpServer(method_connections={"tools/call": ["drop"]}) as server:
        client = _client(server.url, mutating=False)
        with pytest.raises(HttpUpstreamError, match="upstream connection lost") as raised:
            client.call_tool("search", {}, timeout_seconds=10)

        assert raised.value.connection_lost is True
        assert _sent(server, "tools/call") == 1


def test_a_retry_after_a_lost_connection_that_runs_out_of_time_says_so() -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(method_connections={"tools/list": ["drop", "drop"]}) as server:
        # The time is gone once the first request has been taken.
        client = _client(
            server.url,
            mutating=True,
            backoff=1,
            events=events,
            clock=lambda: 1_000.0 if _sent(server, "tools/list") >= 1 else 0.0,
        )

        with pytest.raises(HttpUpstreamTimeout) as raised:
            client.list_tools(timeout_seconds=10)

        assert str(raised.value) == "upstream timed out: remote after a lost connection"
        assert raised.value.after == "a lost connection"
        assert raised.value.status_code is None
        assert raised.value.connection_lost is True
        assert _sent(server, "tools/list") == 1
    # A retry that could not go out is not put on record.
    assert events == []


# ---- what a retry leaves behind -----------------------------------------------


def test_each_retry_is_logged_with_the_answer_that_caused_it() -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(
        method_statuses={"tools/call": [530, 503, 200]}, error_body=TUNNEL_DOWN
    ) as server:
        client = _client(server.url, mutating=False, stateless=True, events=events)

        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND

    assert events == [
        ("upstream.retry", "remote", {"method": "tools/call", "status": 530, "attempt": 1, "attempts": 2}),
        ("upstream.retry", "remote", {"method": "tools/call", "status": 503, "attempt": 2, "attempts": 2}),
    ]


def test_a_call_resent_after_its_session_expired_is_logged() -> None:
    events: list[Event] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [200, 404, 200]}) as server:
        client = _client(server.url, mutating=False, stateless=True, events=events)
        client.call_tool("search", {}, timeout_seconds=10)

        assert client.call_tool("search", {}, timeout_seconds=10) == FOUND

    assert events == [
        (
            "upstream.retry",
            "remote",
            {
                "method": "tools/call",
                "status": 404,
                "attempt": 1,
                "attempts": 1,
                "reason": "session_expired",
            },
        )
    ]


def test_a_retry_whose_time_runs_out_in_its_backoff_is_neither_sent_nor_logged() -> None:
    # The backoff fits in what is left of the allowance when it starts, but the
    # clock reads past the deadline once the wait is over: nothing goes out, so
    # no retry is put on record, and the caller is told what the wait was for.
    events: list[Event] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [429, 200]}) as server:
        began = time.monotonic()

        def read_clock() -> float:
            elapsed = time.monotonic() - began
            return elapsed + (10_000.0 if elapsed > 0.5 else 0.0)

        client = _client(server.url, mutating=True, backoff=1, events=events, clock=read_clock)
        with pytest.raises(HttpUpstreamTimeout) as raised:
            client.call_tool("write", {}, timeout_seconds=10)

        assert str(raised.value) == "upstream timed out: remote after status 429"
        assert raised.value.after == "status 429"
        assert raised.value.status_code == 429
        assert _sent(server, "tools/call") == 1
    assert events == []


def test_a_resend_left_no_time_names_the_answer_it_was_for() -> None:
    # No backoff: the time is gone once the first request has been taken, so
    # the resend finds none left and does not go out.
    events: list[Event] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [429, 200]}) as server:
        client = _client(
            server.url,
            mutating=True,
            events=events,
            clock=lambda: 1_000.0 if _sent(server, "tools/call") >= 1 else 0.0,
        )
        with pytest.raises(HttpUpstreamTimeout) as raised:
            client.call_tool("write", {}, timeout_seconds=10)

        assert str(raised.value) == "upstream timed out: remote after status 429"
        assert raised.value.after == "status 429"
        assert raised.value.status_code == 429
        assert raised.value.connection_lost is False
        assert _sent(server, "tools/call") == 1
    assert events == []


# ---- reading the answer -------------------------------------------------------


def test_the_status_is_read_from_the_error_not_from_its_text() -> None:
    # An upstream name or a redirect target can carry "status 429" in the text,
    # the one status a tool call is sent again after.
    misleading = HttpUpstreamError("upstream failed: status 429", status_code=500)
    unparsed = HttpUpstreamError("upstream HTTP request failed: remote: status 429")

    assert not _is_retryable_http_error(misleading, TOOL_CALL_RETRYABLE_STATUS_CODES)
    assert not _is_retryable_http_error(unparsed, TOOL_CALL_RETRYABLE_STATUS_CODES)
    assert _is_retryable_http_error(
        HttpUpstreamError("x", status_code=429), TOOL_CALL_RETRYABLE_STATUS_CODES
    )
    assert not _is_retryable_http_error(
        HttpUpstreamError("x", status_code=503), TOOL_CALL_RETRYABLE_STATUS_CODES
    )


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("text/html", b"<html>Sign in to continue</html>"),
        ("text/event-stream", b"data: <html>\n\n"),
        ("text/event-stream", b"data: \xff\xfe\n\n"),
    ],
)
def test_an_answer_that_is_not_json_is_an_upstream_error(content_type: str, body: bytes) -> None:
    response = _HttpResponse(status=200, content_type=content_type, body=body)

    with pytest.raises(HttpUpstreamError, match="upstream response is not JSON: remote"):
        _parse_http_response_body(response, "remote")


# ---- a connection that never gave a whole answer ------------------------------


def test_a_stateless_read_cut_short_is_sent_again_and_a_write_is_not() -> None:
    with FakeMcpHttpServer(call_body_missing_bytes=10) as server:
        with pytest.raises(HttpUpstreamError) as raised:
            _client(server.url, mutating=False, stateless=True, attempts=1).call_tool(
                "search", {}, timeout_seconds=10
            )
        assert raised.value.connection_lost is True
        assert _sent(server, "tools/call") == 2

    with FakeMcpHttpServer(call_body_missing_bytes=10) as server:
        with pytest.raises(HttpUpstreamError) as raised:
            _client(server.url, mutating=True).call_tool("write", {}, timeout_seconds=10)
        assert raised.value.connection_lost is True
        assert _sent(server, "tools/call") == 1


@pytest.mark.parametrize(
    ("mutating", "stateless", "tries"),
    [(False, True, 2), (True, False, 1), (False, False, 1), (True, True, 1)],
    ids=["stateless-read", "mutating", "untagged", "mutating-stateless"],
)
def test_a_connection_refused_is_lost_and_retried_only_when_safe(
    mutating: bool, stateless: bool, tries: int
) -> None:
    events: list[Event] = []
    opened: list[str] = []

    def open_and_count(request: urllib.request.Request, *, timeout: float) -> Any:
        assert isinstance(request.data, bytes)
        opened.append(json.loads(request.data)["method"])
        return upstream_http._open(request, timeout=timeout)

    with FakeMcpHttpServer() as server:
        client = _client(
            server.url,
            mutating=mutating,
            stateless=stateless,
            attempts=1,
            events=events,
            open_request=open_and_count,
        )
        # The session is open before the port closes, so what is refused is
        # the tool call itself and not the handshake, which retries regardless.
        client.list_tools(timeout_seconds=10)
        server.close()
        opened.clear()

        with pytest.raises(HttpUpstreamError) as raised:
            client.call_tool("search", {}, timeout_seconds=10)

    assert raised.value.connection_lost is True
    assert opened == ["tools/call"] * tries
    # Neither connection was ever made, so nothing went out and no retry is on record.
    assert events == []


def test_a_retry_whose_resend_finds_the_port_closed_is_not_on_record() -> None:
    # The 429 came back, so the request was sent; the resend never connects.
    events: list[Event] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [429, 200]}) as server:

        def open_after_closing(request: urllib.request.Request, *, timeout: float) -> Any:
            if _sent(server, "tools/call") == 1:
                server.close()
            return upstream_http._open(request, timeout=timeout)

        client = _client(
            server.url, mutating=True, attempts=1, events=events, open_request=open_after_closing
        )

        with pytest.raises(HttpUpstreamError, match="Connection refused") as raised:
            client.call_tool("write", {}, timeout_seconds=10)

        assert raised.value.connection_lost is True
        assert _sent(server, "tools/call") == 1
    assert events == []


def test_a_resend_whose_answer_is_lost_was_still_sent_and_is_on_record() -> None:
    # The request went out on a connected socket; only the answer was lost.
    events: list[Event] = []
    with FakeMcpHttpServer(
        method_statuses={"tools/list": [429]},
        method_connections={"tools/list": ["ok", "drop"]},
    ) as server:
        client = _client(server.url, mutating=True, attempts=1, events=events)

        with pytest.raises(HttpUpstreamError, match="upstream connection lost") as raised:
            client.list_tools(timeout_seconds=10)

        assert raised.value.connection_lost is True
        assert _sent(server, "tools/list") == 2
    assert events == [
        ("upstream.retry", "remote", {"method": "tools/list", "status": 429, "attempt": 1, "attempts": 1})
    ]


def _loopback_tls(tmp_path: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """A server context for 127.0.0.1 and a client context that trusts only it."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("the openssl command is needed to make a loopback certificate")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    return server, ssl.create_default_context(cafile=str(cert))


def test_a_retry_over_tls_is_on_record_once_its_resend_has_gone_out(tmp_path: Path) -> None:
    # Remote upstreams answer over https; the send is marked there the same way.
    server_tls, client_tls = _loopback_tls(tmp_path)
    opener = upstream_http._build_opener(client_tls)
    events: list[Event] = []
    with FakeMcpHttpServer(
        method_statuses={"tools/call": [429, 200]}, tls_context=server_tls
    ) as server:
        client = _client(
            server.url,
            mutating=True,
            events=events,
            open_request=lambda request, *, timeout: upstream_http._open(
                request, timeout=timeout, opener=opener
            ),
        )

        assert client.call_tool("write", {}, timeout_seconds=10) == FOUND
        assert _sent(server, "tools/call") == 2
    assert server.url.startswith("https://")
    assert events == [
        ("upstream.retry", "remote", {"method": "tools/call", "status": 429, "attempt": 1, "attempts": 2})
    ]


# ---- the log never decides what happens ----------------------------------------


def test_a_retry_whose_log_cannot_be_written_still_goes_out() -> None:
    def broken_log(*_event: object) -> None:
        raise OSError("log disk full")

    with FakeMcpHttpServer(method_statuses={"tools/call": [429, 200]}) as server:
        health = HealthPolicy(http_retry_attempts=2, http_retry_backoff_seconds=0)
        upstream = UpstreamConfig(
            name="remote", command=server.url, transport="http", mutating=True, health=health
        )
        client = HttpUpstreamClient(upstream, environ={}, event_logger=broken_log)

        assert client.call_tool("write", {}, timeout_seconds=10) == FOUND
        assert _sent(server, "tools/call") == 2


def test_a_retry_is_put_on_record_once_its_resend_has_gone_out() -> None:
    # Written after the resend, the record cannot claim one that never went
    # out, and a slow log write cannot spend the resend's time.
    events: list[tuple[object, ...]] = []
    with FakeMcpHttpServer(method_statuses={"tools/call": [429, 200]}) as server:
        client = _client(server.url, mutating=True)
        client._event_logger = lambda *event: events.append((*event, _sent(server, "tools/call")))

        assert client.call_tool("write", {}, timeout_seconds=10) == FOUND
        assert _sent(server, "tools/call") == 2
    assert [(event[0], event[2]["status"], event[3]) for event in events] == [
        ("upstream.retry", 429, 2)
    ]
