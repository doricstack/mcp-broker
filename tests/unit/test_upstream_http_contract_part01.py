from __future__ import annotations
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from typing import Any
import pytest
pytestmark = pytest.mark.unit
class FakeMcpHttpServer:
    def __init__(
        self,
        *,
        status: int = 200,
        tools_result: dict[str, Any] | None = None,
        call_error_message: str | None = None,
        notification_error_message: str | None = None,
        list_notification_only: bool = False,
        list_response_id: int | str | None = None,
        method_statuses: dict[str, list[int]] | None = None,
        redirect_to: str | None = None,
    ) -> None:
        self.status = status
        self.redirect_to = redirect_to
        self.method_statuses = {
            method: list(statuses) for method, statuses in (method_statuses or {}).items()
        }
        self.tools_result = tools_result or {
            "tools": [
                {
                    "name": "search_repositories",
                    "description": "Search repositories",
                }
            ]
        }
        self.call_error_message = call_error_message
        self.notification_error_message = notification_error_message
        self.list_notification_only = list_notification_only
        self.list_response_id = list_response_id
        self.records: list[dict[str, Any]] = []
        self._server = _FakeThreadingHttpServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever)
        self._thread.daemon = True

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}/mcp"

    def __enter__(self) -> "FakeMcpHttpServer":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._thread.join(timeout=2)
        self._server.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.close_connection = True
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                if owner.redirect_to is not None:
                    self.send_response(302)
                    self.send_header("Location", owner.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload = json.loads(raw.decode("utf-8"))
                owner.records.append(
                    {
                        "method": payload.get("method"),
                        "params": payload.get("params"),
                        "payload": payload,
                        "headers": dict(self.headers),
                    }
                )
                method_statuses = owner.method_statuses.get(str(payload.get("method")), [])
                status = method_statuses.pop(0) if method_statuses else owner.status
                if status != 200:
                    body = b"auth failed"
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if payload.get("method") == "initialize":
                    self._send_json(
                        payload["id"],
                        {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "serverInfo": {"name": "fake-remote-repo", "version": "1.0.0"},
                        },
                        session_id="session-1",
                    )
                    return
                if payload.get("method") == "notifications/initialized":
                    if owner.notification_error_message is not None:
                        self._send_error(payload.get("id"), owner.notification_error_message)
                        return
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                if payload.get("method") == "tools/list":
                    if owner.list_notification_only:
                        self._send_raw_json({"jsonrpc": "2.0", "method": "notifications/progress"})
                        return
                    self._send_sse(payload["id"], owner.tools_result)
                    return
                if payload.get("method") == "tools/call":
                    if owner.call_error_message is not None:
                        self._send_error(payload["id"], owner.call_error_message)
                        return
                    self._send_json(
                        payload["id"],
                        {"content": [{"type": "text", "text": "repo result"}]},
                    )
                    return
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                return

            def _send_json(
                self,
                request_id: int,
                result: dict[str, Any],
                *,
                session_id: str | None = None,
            ) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "close")
                if session_id is not None:
                    self.send_header("Mcp-Session-Id", session_id)
                body = json.dumps(
                    {"jsonrpc": "2.0", "id": request_id, "result": result},
                ).encode("utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_sse(self, request_id: int, result: dict[str, Any]) -> None:
                response_id = owner.list_response_id
                if response_id is None:
                    response_id = request_id
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                body = (
                    b"event: message\n"
                    + b"data: "
                    + json.dumps(
                        {"jsonrpc": "2.0", "id": response_id, "result": result},
                    ).encode("utf-8")
                    + b"\n\n"
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_error(self, request_id: int | None, message: str) -> None:
                self._send_raw_json(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32000, "message": message},
                    }
                )

            def _send_raw_json(self, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler
class _FakeThreadingHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
def _header(headers: dict[str, str], name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    raise KeyError(name)

def test_http_upstream_initializes_lists_tools_and_reuses_session_header() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer() as server:
        upstream = UpstreamConfig(
            name="remote-repo",
            command=server.url,
            transport="http",
            env={"GITHUB_PERSONAL_ACCESS_TOKEN": "UNIT_GITHUB_TOKEN"},
        )
        client = HttpUpstreamClient(
            upstream,
            environ={"UNIT_GITHUB_TOKEN": "unit-test-token"},
        )

        tools = client.list_tools(timeout_seconds=2)

    assert tools == [{"name": "search_repositories", "description": "Search repositories"}]
    assert [record["method"] for record in server.records] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]
    assert server.records[0]["headers"]["Authorization"] == "Bearer unit-test-token"
    assert server.records[0]["headers"]["Accept"] == "application/json, text/event-stream"
    assert server.records[0]["headers"]["Content-Type"] == "application/json"
    assert (
        _header(server.records[0]["headers"], "MCP-Protocol-Version")
        == SUPPORTED_PROTOCOL_VERSIONS[0]
    )
    assert "Mcp-Session-Id" not in server.records[0]["headers"]
    assert _header(server.records[2]["headers"], "Mcp-Session-Id") == "session-1"

def test_http_upstream_initialize_payload_contract() -> None:
    from mcp_broker import __version__
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(name="remote-repo", command=server.url, transport="http"),
            environ={},
        )

        client.list_tools(timeout_seconds=2)

    assert server.records[0]["payload"] == {
        "jsonrpc": "2.0",
        "id": 0,
        "method": "initialize",
        "params": {
            "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
            "capabilities": {},
            "clientInfo": {"name": "mcp-broker", "version": __version__},
        },
    }
    assert server.records[1]["payload"] == {
        "jsonrpc": "2.0",
        "method": "notifications/initialized",
    }

def test_http_upstream_initial_health_is_configured_without_error() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote-repo", command="https://example.invalid/mcp", transport="http"),
        environ={},
    )

    assert client.health_snapshot() == {
        "state": "configured",
        "pid": None,
        "cpu_percent": None,
        "memory_mb": None,
        "restarts": 0,
        "last_error": None,
    }
    assert client._initialized is False

def test_http_upstream_calls_tool_with_json_response() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer() as server:
        upstream = UpstreamConfig(name="remote-repo", command=server.url, transport="http")
        client = HttpUpstreamClient(upstream, environ={})

        response = client.call_tool(
            "search_repositories",
            {"query": "mcp-broker"},
            timeout_seconds=2,
        )

    assert response == {"content": [{"type": "text", "text": "repo result"}]}
    assert server.records[-1]["method"] == "tools/call"
    assert server.records[-1]["params"] == {
        "name": "search_repositories",
        "arguments": {"query": "mcp-broker"},
    }
    assert client.health_snapshot()["last_error"] is None

def test_http_upstream_reuses_existing_initialization_for_later_calls() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer() as server:
        upstream = UpstreamConfig(name="remote-repo", command=server.url, transport="http")
        client = HttpUpstreamClient(upstream, environ={})

        tools = client.list_tools(timeout_seconds=2)
        response = client.call_tool(
            "search_repositories",
            {"query": "mcp-broker"},
            timeout_seconds=2,
        )

    assert tools == [{"name": "search_repositories", "description": "Search repositories"}]
    assert response == {"content": [{"type": "text", "text": "repo result"}]}
    assert [record["method"] for record in server.records] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    assert _header(server.records[2]["headers"], "Mcp-Session-Id") == "session-1"
    assert _header(server.records[3]["headers"], "Mcp-Session-Id") == "session-1"

def test_http_upstream_errors_do_not_include_token_values() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer(status=401) as server:
        upstream = UpstreamConfig(
            name="remote-repo",
            command=server.url,
            transport="http",
            env={"GITHUB_PERSONAL_ACCESS_TOKEN": "UNIT_GITHUB_TOKEN"},
        )
        client = HttpUpstreamClient(
            upstream,
            environ={"UNIT_GITHUB_TOKEN": "unit-test-token"},
        )

        with pytest.raises(HttpUpstreamError) as exc:
            client.list_tools(timeout_seconds=2)

    assert "status 401" in str(exc.value)
    assert "unit-test-token" not in str(exc.value)
    assert [record["method"] for record in server.records] == ["initialize"]

def test_http_upstream_retries_transient_status_and_reuses_session_header() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.schema import HealthPolicy
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer(method_statuses={"tools/list": [503, 200]}) as server:
        upstream = UpstreamConfig(
            name="remote",
            command=server.url,
            transport="http",
            health=HealthPolicy(http_retry_attempts=1, http_retry_backoff_seconds=0),
        )
        client = HttpUpstreamClient(upstream, environ={})

        tools = client.list_tools(timeout_seconds=2)

    assert tools == [{"name": "search_repositories", "description": "Search repositories"}]
    assert client.health_snapshot()["last_error"] is None
    assert [record["method"] for record in server.records] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/list",
    ]
    assert _header(server.records[2]["headers"], "Mcp-Session-Id") == "session-1"
    assert _header(server.records[3]["headers"], "Mcp-Session-Id") == "session-1"

@pytest.mark.error_simulation
def test_http_upstream_retry_uses_configured_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.schema import HealthPolicy
    from mcp_broker import upstream_http
    from mcp_broker.upstream_http import HttpUpstreamClient

    sleeps: list[int] = []
    monkeypatch.setattr(upstream_http, "_retry_wait", sleeps.append)

    with FakeMcpHttpServer(method_statuses={"tools/list": [503, 200]}) as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote",
                command=server.url,
                transport="http",
                health=HealthPolicy(
                    http_retry_attempts=1,
                    http_retry_backoff_seconds=2,
                ),
            ),
            environ={},
        )

        client.list_tools(timeout_seconds=2)

    assert sleeps == [2]

def test_http_upstream_does_not_retry_non_retryable_status() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.schema import HealthPolicy
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer(method_statuses={"tools/list": [404, 200]}) as server:
        upstream = UpstreamConfig(
            name="remote",
            command=server.url,
            transport="http",
            health=HealthPolicy(http_retry_attempts=1, http_retry_backoff_seconds=0),
        )
        client = HttpUpstreamClient(upstream, environ={})

        with pytest.raises(HttpUpstreamError, match="status 404"):
            client.list_tools(timeout_seconds=2)

    assert [record["method"] for record in server.records] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]

@pytest.mark.error_simulation
def test_http_upstream_does_not_retry_timeout_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.schema import HealthPolicy
    from mcp_broker.upstream_http import (
        HttpUpstreamClient,
        HttpUpstreamTimeout,
    )

    client = HttpUpstreamClient(
        UpstreamConfig(
            name="remote",
            command="https://example.invalid/mcp",
            transport="http",
            health=HealthPolicy(http_retry_attempts=2, http_retry_backoff_seconds=0),
        ),
        environ={},
    )
    calls = 0

    def fail_once(*_args: object, **_kwargs: object) -> None:
        nonlocal calls
        calls += 1
        raise HttpUpstreamTimeout("upstream timed out: remote")

    monkeypatch.setattr(client, "_http_post_once", fail_once)

    with pytest.raises(HttpUpstreamTimeout, match="upstream timed out: remote"):
        client._http_post({"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, timeout_seconds=1)

    assert calls == 1

@pytest.mark.error_simulation
@pytest.mark.parametrize("backoff_seconds", [0, 7])
def test_retry_wait_passes_configured_backoff_to_event_wait(
    backoff_seconds: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_http
    from mcp_broker.upstream_http import _retry_wait

    waits: list[int | None] = []

    class RecordingEvent:
        def wait(self, timeout: int | None) -> None:
            waits.append(timeout)

    monkeypatch.setattr(upstream_http.threading, "Event", RecordingEvent)

    _retry_wait(backoff_seconds)

    assert waits == [backoff_seconds]

@pytest.mark.error_simulation
def test_http_upstream_retry_attempts_are_exhausted_exactly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.schema import HealthPolicy
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    client = HttpUpstreamClient(
        UpstreamConfig(
            name="remote",
            command="https://example.invalid/mcp",
            transport="http",
            health=HealthPolicy(http_retry_attempts=2, http_retry_backoff_seconds=0),
        ),
        environ={},
    )
    calls: list[int] = []

    def fail_with_retryable_status(*_args: object, **_kwargs: object) -> None:
        calls.append(len(calls))
        if len(calls) > 3:
            raise AssertionError("retry budget was not exhausted")
        raise HttpUpstreamError("upstream HTTP request failed: remote: status 503")

    monkeypatch.setattr(client, "_http_post_once", fail_with_retryable_status)

    with pytest.raises(HttpUpstreamError, match="status 503"):
        client._http_post({"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, timeout_seconds=1)

    assert calls == [0, 1, 2]

@pytest.mark.error_simulation
def test_http_upstream_retry_budget_does_not_grow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.schema import HealthPolicy
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    client = HttpUpstreamClient(
        UpstreamConfig(
            name="remote",
            command="https://example.invalid/mcp",
            transport="http",
            health=HealthPolicy(http_retry_attempts=1, http_retry_backoff_seconds=0),
        ),
        environ={},
    )
    calls = 0

    def fail_with_retryable_status(*_args: object, **_kwargs: object) -> None:
        nonlocal calls
        calls += 1
        if calls > 2:
            raise AssertionError("retry loop exceeded configured budget")
        raise HttpUpstreamError("upstream HTTP request failed: remote: status 503")

    monkeypatch.setattr(client, "_http_post_once", fail_with_retryable_status)

    with pytest.raises(HttpUpstreamError, match="status 503"):
        client._http_post({"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, timeout_seconds=1)

    assert calls == 2

@pytest.mark.error_simulation
def test_http_upstream_public_methods_forward_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote", command="https://example.invalid/mcp", transport="http"),
        environ={},
    )
    calls: list[tuple[str, dict[str, Any] | None, int]] = []

    def jsonrpc_request(
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        calls.append((method, params, timeout_seconds))
        if method == "tools/list":
            return {"tools": [{"name": "search"}]}
        return {"content": [{"type": "text", "text": "ok"}]}

    monkeypatch.setattr(client, "_jsonrpc_request", jsonrpc_request)

    assert client.list_tools(timeout_seconds=17) == [{"name": "search"}]
    assert client.call_tool("search", {"q": "mcp"}, timeout_seconds=23) == {
        "content": [{"type": "text", "text": "ok"}]
    }
    assert calls == [
        ("tools/list", None, 17),
        ("tools/call", {"name": "search", "arguments": {"q": "mcp"}}, 23),
    ]

@pytest.mark.error_simulation
def test_http_upstream_jsonrpc_request_forwards_timeout_to_initialize_and_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote", command="https://example.invalid/mcp", transport="http"),
        environ={},
    )
    calls: list[tuple[str, int]] = []

    def initialize(*, timeout_seconds: int) -> None:
        calls.append(("initialize", timeout_seconds))
        client._initialized = True

    def post_jsonrpc(
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        expected_id: int,
    ) -> dict[str, Any]:
        calls.append((f"post:{payload['method']}:{expected_id}", timeout_seconds))
        return {"jsonrpc": "2.0", "id": expected_id, "result": {"ok": True}}

    monkeypatch.setattr(client, "_initialize", initialize)
    monkeypatch.setattr(client, "_post_jsonrpc", post_jsonrpc)

    assert client._jsonrpc_request("tools/list", None, timeout_seconds=31) == {"ok": True}
    assert calls == [("initialize", 31), ("post:tools/list:0", 31)]

@pytest.mark.error_simulation
def test_http_upstream_post_helpers_forward_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker import upstream_http
    from mcp_broker.upstream_http import HttpUpstreamClient

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote", command="https://example.invalid/mcp", transport="http"),
        environ={},
    )
    calls: list[tuple[str, int]] = []

    def http_post(payload: dict[str, Any], *, timeout_seconds: int) -> upstream_http._HttpResponse:
        calls.append((str(payload["method"]), timeout_seconds))
        if payload["method"] == "notifications/initialized":
            return upstream_http._HttpResponse(status=202, content_type="", body=b"")
        return upstream_http._HttpResponse(
            status=200,
            content_type="application/json",
            body=b'{"jsonrpc":"2.0","id":7,"result":{"ok":true}}',
        )

    monkeypatch.setattr(client, "_http_post", http_post)

    assert client._post_jsonrpc(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/list"},
        timeout_seconds=41,
        expected_id=7,
    ) == {"jsonrpc": "2.0", "id": 7, "result": {"ok": True}}
    client._post_notification(
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        timeout_seconds=43,
    )
    assert calls == [("tools/list", 41), ("notifications/initialized", 43)]

@pytest.mark.error_simulation
def test_http_upstream_initialize_forwards_timeout_to_each_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote", command="https://example.invalid/mcp", transport="http"),
        environ={},
    )
    calls: list[tuple[str, int]] = []

    def post_jsonrpc(
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        expected_id: int,
    ) -> dict[str, Any]:
        calls.append((f"request:{payload['method']}:{expected_id}", timeout_seconds))
        return {"jsonrpc": "2.0", "id": expected_id, "result": {}}

    def post_notification(payload: dict[str, Any], *, timeout_seconds: int) -> None:
        calls.append((f"notification:{payload['method']}", timeout_seconds))

    monkeypatch.setattr(client, "_post_jsonrpc", post_jsonrpc)
    monkeypatch.setattr(client, "_post_notification", post_notification)

    client._initialize(timeout_seconds=47)

    assert calls == [
        ("request:initialize:0", 47),
        ("notification:notifications/initialized", 47),
    ]


def test_http_upstream_sends_configured_headers_from_its_env_values() -> None:
    """A remote endpoint can authorize on a header other than a bearer token.

    Cloudflare Access is the one that made this necessary (2026-11-27): the
    broker on the work lane has to present a service-token pair, and the value
    must come from the upstream's own env rather than from the config file.
    """
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=server.url,
                transport="http",
                env={
                    "ACCESS_CLIENT_ID": "UNIT_ACCESS_CLIENT_ID",
                    "ACCESS_CLIENT_SECRET": "UNIT_ACCESS_CLIENT_SECRET",
                    "GITHUB_PERSONAL_ACCESS_TOKEN": "UNIT_GITHUB_TOKEN",
                },
                http_headers={
                    "CF-Access-Client-Id": "ACCESS_CLIENT_ID",
                    "CF-Access-Client-Secret": "ACCESS_CLIENT_SECRET",
                },
            ),
            environ={
                "UNIT_ACCESS_CLIENT_ID": "id.example",
                "UNIT_ACCESS_CLIENT_SECRET": "secret.example",
                "UNIT_GITHUB_TOKEN": "unit-test-token",
            },
        )

        client.list_tools(timeout_seconds=2)

    assert server.records, "the client sent nothing"
    for record in server.records:
        assert _header(record["headers"], "CF-Access-Client-Id") == "id.example"
        assert _header(record["headers"], "CF-Access-Client-Secret") == "secret.example"
        # The bearer token is unaffected: the two mechanisms coexist.
        assert _header(record["headers"], "Authorization") == "Bearer unit-test-token"


def test_a_header_with_no_value_names_the_header_and_the_target() -> None:
    """The parse refuses this, so only a directly built upstream can reach it.

    A configured upstream names a declared target, and `resolve_environment`
    raises for a declared target with no value. Built in code, the mapping can
    still point at nothing, and then the failure must name both halves rather
    than reach the wire as an empty header.
    """
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    client = HttpUpstreamClient(
        UpstreamConfig(
            name="remote-repo",
            command="http://127.0.0.1:1/mcp",
            transport="http",
            http_headers={"CF-Access-Client-Secret": "ACCESS_CLIENT_SECRET"},
        ),
        environ={},
    )

    with pytest.raises(HttpUpstreamError) as caught:
        client.list_tools(timeout_seconds=1)

    message = str(caught.value)
    assert "CF-Access-Client-Secret" in message
    assert "ACCESS_CLIENT_SECRET" in message


def test_a_declared_env_value_with_no_source_is_an_http_error() -> None:
    """A missing host variable surfaces as the upstream's own error type.

    `resolve_environment` raises ValueError; before 2026-11-27 that escaped the
    HTTP client as a bare ValueError, outside the error type every caller
    handles.
    """
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    client = HttpUpstreamClient(
        UpstreamConfig(
            name="remote-repo",
            command="http://127.0.0.1:1/mcp",
            transport="http",
            env={"ACCESS_CLIENT_ID": "UNIT_ACCESS_CLIENT_ID"},
        ),
        environ={},
    )

    with pytest.raises(HttpUpstreamError) as caught:
        client.list_tools(timeout_seconds=1)

    assert "UNIT_ACCESS_CLIENT_ID" in str(caught.value)


@pytest.mark.parametrize("line_break", ["\r\n", "\r", "\n"])
def test_a_header_value_with_a_line_break_never_reaches_the_wire(line_break: str) -> None:
    """A CR or LF in a value would split one header into two, on its own or together."""
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=server.url,
                transport="http",
                env={"ACCESS_CLIENT_ID": "UNIT_ACCESS_CLIENT_ID"},
                http_headers={"CF-Access-Client-Id": "ACCESS_CLIENT_ID"},
            ),
            environ={"UNIT_ACCESS_CLIENT_ID": f"id.example{line_break}X-Injected: 1"},
        )

        with pytest.raises(HttpUpstreamError) as caught:
            client.list_tools(timeout_seconds=2)

    assert "line break" in str(caught.value)
    assert server.records == [], "a split header must never be sent"


def test_a_configured_authorization_header_owns_that_header() -> None:
    """A configured `Authorization` replaces the bearer mechanism outright."""
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=server.url,
                transport="http",
                env={
                    "SERVICE_AUTH": "UNIT_SERVICE_AUTH",
                    "GITHUB_PERSONAL_ACCESS_TOKEN": "UNIT_GITHUB_TOKEN",
                },
                http_headers={"Authorization": "SERVICE_AUTH"},
            ),
            environ={
                "UNIT_SERVICE_AUTH": "Basic dW5pdDp0ZXN0",
                "UNIT_GITHUB_TOKEN": "unit-test-token",
            },
        )

        client.list_tools(timeout_seconds=2)

    assert server.records, "the client sent nothing"
    for record in server.records:
        assert _header(record["headers"], "Authorization") == "Basic dW5pdDp0ZXN0"


def test_an_authorization_header_matcher_ignores_case() -> None:
    """A configured `AUTHORIZATION` owns that header whatever its spelling.

    The bearer is emitted under the name `Authorization`, so a differently
    spelled configured header would leave two authorization headers on one
    request and the endpoint would see whichever one the library kept.
    """
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    client = HttpUpstreamClient(
        UpstreamConfig(
            name="remote-repo",
            command="https://example.invalid/mcp",
            transport="http",
            env={
                "SERVICE_AUTH": "UNIT_SERVICE_AUTH",
                "GITHUB_PERSONAL_ACCESS_TOKEN": "UNIT_GITHUB_TOKEN",
            },
            http_headers={"AUTHORIZATION": "SERVICE_AUTH"},
        ),
        environ={
            "UNIT_SERVICE_AUTH": "Basic dW5pdDp0ZXN0",
            "UNIT_GITHUB_TOKEN": "unit-test-token",
        },
    )

    headers = client._headers()

    authorization = [key for key in headers if key.lower() == "authorization"]
    assert authorization == ["AUTHORIZATION"]
    assert headers["AUTHORIZATION"] == "Basic dW5pdDp0ZXN0"


def test_a_target_named_authorization_can_feed_another_header_instead() -> None:
    """The raw target value is the header's value, with no bearer prefix added."""
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=server.url,
                transport="http",
                env={"AUTHORIZATION": "UNIT_HTTP_AUTHORIZATION"},
                http_headers={"X-Service-Auth": "AUTHORIZATION"},
            ),
            environ={"UNIT_HTTP_AUTHORIZATION": "unit-raw-value"},
        )

        client.list_tools(timeout_seconds=2)

    assert server.records, "the client sent nothing"
    for record in server.records:
        assert _header(record["headers"], "X-Service-Auth") == "unit-raw-value"
        assert not [
            key for key in record["headers"] if key.lower() == "authorization"
        ]


def test_a_header_source_named_token_is_not_also_the_bearer() -> None:
    """A target feeding a configured header is never a bearer source.

    The bearer scan takes any env target ending in `_TOKEN`. A service-token
    secret named that way would otherwise be sent twice: once as its own header
    and once as `Authorization: Bearer`, and a second such target would make
    every call fail as ambiguous.
    """
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=server.url,
                transport="http",
                env={"ACCESS_TOKEN": "UNIT_ACCESS_TOKEN"},
                http_headers={"CF-Access-Client-Secret": "ACCESS_TOKEN"},
            ),
            environ={"UNIT_ACCESS_TOKEN": "secret.example"},
        )

        client.list_tools(timeout_seconds=2)

    assert server.records, "the client sent nothing"
    for record in server.records:
        assert _header(record["headers"], "CF-Access-Client-Secret") == "secret.example"
        assert not [
            key for key in record["headers"] if key.lower() == "authorization"
        ]


def test_a_header_source_does_not_make_the_bearer_ambiguous() -> None:
    """Two `_TOKEN` targets are fine when one of them only feeds a header."""
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=server.url,
                transport="http",
                env={
                    "ACCESS_TOKEN": "UNIT_ACCESS_TOKEN",
                    "GITHUB_PERSONAL_ACCESS_TOKEN": "UNIT_GITHUB_TOKEN",
                },
                http_headers={"CF-Access-Client-Secret": "ACCESS_TOKEN"},
            ),
            environ={
                "UNIT_ACCESS_TOKEN": "secret.example",
                "UNIT_GITHUB_TOKEN": "unit-test-token",
            },
        )

        client.list_tools(timeout_seconds=2)

    assert server.records, "the client sent nothing"
    for record in server.records:
        assert _header(record["headers"], "CF-Access-Client-Secret") == "secret.example"
        assert _header(record["headers"], "Authorization") == "Bearer unit-test-token"


@pytest.mark.parametrize("line_break", ["\r\n", "\r", "\n"])
def test_a_bearer_token_with_a_line_break_never_reaches_the_wire(line_break: str) -> None:
    """`http.client` rejects this with a bare ValueError, outside the handled type.

    Either byte alone splits the header; the pair is not the only case.
    """
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=server.url,
                transport="http",
                env={"AUTHORIZATION": "UNIT_HTTP_AUTHORIZATION"},
            ),
            environ={"UNIT_HTTP_AUTHORIZATION": f"Bearer tok{line_break}X-Injected: 1"},
        )

        with pytest.raises(HttpUpstreamError) as caught:
            client.list_tools(timeout_seconds=2)

    assert "line break" in str(caught.value)
    assert server.records == [], "a split header must never be sent"


@pytest.mark.parametrize(
    ("header_name", "env_name", "message"),
    [
        ("Host", "HOST", "is set by the broker"),
        ("hOsT", "HOST", "is set by the broker"),
        ("Mcp-Session-Id", "SESSION_ID", "is set by the broker"),
        ("Bad Header", "BAD_HEADER", "is not an HTTP token"),
        ("No\r\nBreak", "NO_BREAK", "is not an HTTP token"),
    ],
)
def test_http_upstream_refuses_a_header_the_config_would_refuse(
    header_name: str,
    env_name: str,
    message: str,
) -> None:
    """An upstream built directly skips the config parse, so the client refuses too."""
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=server.url,
                transport="http",
                env={env_name: "UNIT_HEADER_SOURCE"},
                http_headers={header_name: env_name},
            ),
            environ={"UNIT_HEADER_SOURCE": "secret"},
        )

        with pytest.raises(HttpUpstreamError) as caught:
            client.list_tools(timeout_seconds=2)

    assert message in str(caught.value)
    assert server.records == [], "a refused header must never be sent"


def test_http_upstream_refuses_two_spellings_of_one_header() -> None:
    """The request library capitalizes names, so the second spelling would be
    silently dropped; an upstream built directly gets the same refusal the
    config parse gives."""
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer() as server:
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=server.url,
                transport="http",
                env={"UNIT_KEY_ONE": "UNIT_KEY_ONE", "UNIT_KEY_TWO": "UNIT_KEY_TWO"},
                http_headers={"X-Api-Key": "UNIT_KEY_ONE", "x-api-key": "UNIT_KEY_TWO"},
            ),
            environ={"UNIT_KEY_ONE": "one", "UNIT_KEY_TWO": "two"},
        )

        with pytest.raises(HttpUpstreamError) as caught:
            client.list_tools(timeout_seconds=2)

    # The whole sentence: both spellings, in the order the upstream lists them.
    # A substring lets a mutant put anything where the first spelling belongs,
    # and a tail check lets it add text after the end.
    assert str(caught.value) == (
        "header x-api-key and X-Api-Key for upstream remote-repo differ only in "
        "case; the request library would keep one and drop the other"
    )
    assert server.records == [], "a refused header must never be sent"


def test_http_upstream_refuses_a_redirect_instead_of_following_it() -> None:
    """urllib's redirect handler strips only the body headers, so a 3xx would
    carry the bearer and every configured header to whatever host it names."""
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer() as target, FakeMcpHttpServer(redirect_to="") as origin:
        origin.redirect_to = target.url
        client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=origin.url,
                transport="http",
                env={
                    "AUTHORIZATION": "UNIT_REDIRECT_TOKEN",
                    "ACCESS_CLIENT_SECRET": "UNIT_REDIRECT_SECRET",
                },
                http_headers={"CF-Access-Client-Secret": "ACCESS_CLIENT_SECRET"},
            ),
            environ={
                "UNIT_REDIRECT_TOKEN": "unit-token",
                "UNIT_REDIRECT_SECRET": "unit-secret",
            },
        )

        with pytest.raises(HttpUpstreamError) as caught:
            client.list_tools(timeout_seconds=2)

    assert "redirect" in str(caught.value)
    assert target.records == [], "no request may reach the redirect target"
