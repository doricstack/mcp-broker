"""What the broker writes itself about an HTTP upstream request that failed.

The caller gets the whole message, the upstream's words included. `log_text`
holds only the broker's words, for the log and the status snapshot, and names
what went wrong without quoting the upstream.
"""

from __future__ import annotations

import socket

import pytest

from mcp_broker import upstream_http
from mcp_broker.config import UpstreamConfig
from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError
from tests.unit.test_upstream_http_contract_part01 import FakeMcpHttpServer

pytestmark = pytest.mark.unit


def _client(url: str) -> HttpUpstreamClient:
    return HttpUpstreamClient(
        UpstreamConfig(name="remote", command=url, transport="http"), environ={}
    )


def _closed_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        return int(listener.getsockname()[1])


def test_a_reply_to_another_request_is_logged_without_its_identity() -> None:
    with FakeMcpHttpServer(list_response_id="wrong") as server:
        client = _client(server.url)
        with pytest.raises(HttpUpstreamError) as raised:
            client.list_tools(timeout_seconds=5)

    assert str(raised.value) == (
        "upstream response id mismatch: remote: expected 1, received id='wrong'"
    )
    assert raised.value.log_text == "upstream response id mismatch: remote"
    assert client.health_snapshot()["last_error"] == "upstream response id mismatch: remote"


def test_a_refused_notification_is_logged_without_the_upstreams_words() -> None:
    with FakeMcpHttpServer(notification_error_message="init denied for key k-123") as server:
        client = _client(server.url)
        with pytest.raises(HttpUpstreamError) as raised:
            client.list_tools(timeout_seconds=5)

    assert str(raised.value) == "upstream notification failed: remote: init denied for key k-123"
    assert raised.value.log_text == "upstream notification failed: remote"
    assert client.health_snapshot()["last_error"] == "upstream notification failed: remote"


def test_a_result_for_another_request_is_logged_without_its_identity() -> None:
    client = _client("https://example.invalid/mcp")
    with pytest.raises(HttpUpstreamError) as raised:
        client._result_from_response(
            {"jsonrpc": "2.0", "id": "wrong", "method": "tools/list", "result": {}}, 0
        )

    assert str(raised.value) == (
        "upstream response id mismatch: remote: expected 0, "
        "received id='wrong', method='tools/list'"
    )
    assert raised.value.log_text == "upstream response id mismatch: remote"
    assert raised.value.status_code is None


def test_a_refused_connection_is_logged_by_its_kind() -> None:
    client = _client(f"http://127.0.0.1:{_closed_port()}/mcp")
    with pytest.raises(HttpUpstreamError) as raised:
        client.list_tools(timeout_seconds=5)

    assert "Connection refused" in str(raised.value)
    assert raised.value.log_text == "upstream HTTP request failed: remote: ConnectionRefusedError"
    assert raised.value.connection_lost is True
    assert raised.value.status_code is None


def test_a_request_urllib_cannot_send_is_logged_as_not_sent() -> None:
    client = _client("nope://127.0.0.1/mcp")
    with pytest.raises(HttpUpstreamError) as raised:
        client.list_tools(timeout_seconds=5)

    assert str(raised.value) == "upstream HTTP request failed: remote: unknown url type: nope"
    assert raised.value.log_text == "upstream HTTP request failed: remote: request not sent"
    assert raised.value.connection_lost is False


def test_a_redirect_without_a_location_says_so() -> None:
    with FakeMcpHttpServer(redirect_to="") as server:
        client = _client(server.url)
        with pytest.raises(HttpUpstreamError) as raised:
            client.list_tools(timeout_seconds=5)

    assert str(raised.value) == (
        "upstream HTTP request failed: remote: upstream redirected without a Location; "
        "the configured URL must be the endpoint"
    )
    assert raised.value.log_text == "upstream HTTP request failed: remote: redirect refused"
    assert raised.value.connection_lost is False


@pytest.mark.parametrize(
    ("connection", "kind"),
    [("drop", "RemoteDisconnected"), ("reset", "ConnectionResetError"), ("garbage", "BadStatusLine")],
)
def test_a_lost_connection_names_how_it_was_lost(connection: str, kind: str) -> None:
    with FakeMcpHttpServer(method_connections={"tools/list": [connection] * 3}) as server:
        client = _client(server.url)
        with pytest.raises(HttpUpstreamError) as raised:
            client.list_tools(timeout_seconds=5)

    assert str(raised.value) == f"upstream connection lost: remote: {kind}"
    assert raised.value.connection_lost is True
    assert raised.value.status_code is None


def test_a_last_event_stream_message_that_is_not_json_names_the_upstream() -> None:
    with pytest.raises(HttpUpstreamError) as raised:
        upstream_http._parse_sse_response(b"event: message\ndata: {not json", "remote")

    assert str(raised.value) == "upstream response is not JSON: remote"
    assert raised.value.log_text == "upstream response is not JSON: remote"
    assert raised.value.connection_lost is False
