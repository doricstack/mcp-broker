"""A tool call is only sent again when the upstream says it did not take it."""

from __future__ import annotations

import pytest

from mcp_broker.config import UpstreamConfig
from mcp_broker.schema import HealthPolicy
from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError
from tests.unit.test_upstream_http_contract_part01 import FakeMcpHttpServer

pytestmark = pytest.mark.unit

FOUND = {"content": [{"type": "text", "text": "repo result"}]}


def _client(url: str) -> HttpUpstreamClient:
    health = HealthPolicy(http_retry_attempts=2, http_retry_backoff_seconds=0)
    upstream = UpstreamConfig(name="remote", command=url, transport="http", health=health)
    return HttpUpstreamClient(upstream, environ={})


def _sent(server: FakeMcpHttpServer, method: str) -> int:
    return [record["method"] for record in server.records].count(method)


@pytest.mark.parametrize("status", [500, 502, 504])
def test_a_tool_call_that_may_have_acted_is_not_sent_again(status: int) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [status, 200]}) as server:
        with pytest.raises(HttpUpstreamError, match=f"remote: status {status}"):
            _client(server.url).call_tool("search", {}, timeout_seconds=10)

        assert _sent(server, "tools/call") == 1


@pytest.mark.parametrize("status", [429, 503])
def test_a_tool_call_the_upstream_did_not_take_is_sent_again(status: int) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/call": [status, 200]}) as server:
        assert _client(server.url).call_tool("search", {}, timeout_seconds=10) == FOUND

        assert _sent(server, "tools/call") == 2


@pytest.mark.parametrize("status", [500, 502, 504])
def test_a_request_that_only_reads_is_sent_again(status: int) -> None:
    with FakeMcpHttpServer(method_statuses={"tools/list": [status, 200]}) as server:
        assert _client(server.url).list_tools(timeout_seconds=10)

        assert _sent(server, "tools/list") == 2
