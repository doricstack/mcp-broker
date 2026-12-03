from __future__ import annotations
from email.message import Message
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from typing import Any
import urllib.request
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
    ) -> None:
        self.status = status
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
        return f"http://127.0.0.1:{self._server.server_port}/mcp"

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
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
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

            def log_message(self, format: str, *args: Any) -> None:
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

def test_http_upstream_http_post_forwards_timeout_to_attempt() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    calls: list[int] = []

    class FineResponse:
        status = 200
        unread = b"{}"
        length = 0
        headers: dict[str, str] = {}

        def __enter__(self) -> "FineResponse":
            return self

        def __exit__(self, *_exc_info: object) -> None:
            return None

        def read1(self, size: int) -> bytes:
            piece, self.unread = self.unread[:size], self.unread[size:]
            return piece

    def open_request(request: urllib.request.Request, *, timeout: int) -> FineResponse:
        calls.append(timeout)
        return FineResponse()

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote", command="https://example.invalid/mcp", transport="http"),
        environ={},
        open_request=open_request,
    )
    client._http_post({"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, timeout_seconds=59)

    assert calls == [59]

def test_http_post_once_builds_exact_request_and_response() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
    from mcp_broker.upstream_http import HttpUpstreamClient

    headers = Message()
    headers["Content-Type"] = "application/json"
    headers["Mcp-Session-Id"] = "remote-session"
    captured: dict[str, Any] = {}

    class FakeResponse:
        status = 200
        unread = b'{"jsonrpc":"2.0","id":0,"result":{"ok":true}}'
        length = 0

        def __init__(self) -> None:
            self.headers = headers

        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *_exc_info: object) -> None:
            return None

        def read1(self, size: int) -> bytes:
            piece, self.unread = self.unread[:size], self.unread[size:]
            return piece

    def fake_urlopen(request: urllib.request.Request, *, timeout: int) -> FakeResponse:
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["explicit_method"] = request.method
        captured["data"] = request.data
        captured["headers"] = {key.lower(): value for key, value in request.header_items()}
        captured["timeout"] = timeout
        return FakeResponse()

    client = HttpUpstreamClient(
        UpstreamConfig(
            name="remote",
            command="https://example.invalid/mcp",
            transport="http",
            env={"REMOTE_TOKEN": "UNIT_REMOTE_TOKEN"},
        ),
        environ={"UNIT_REMOTE_TOKEN": "token-value"},
        open_request=fake_urlopen,
    )
    response = client._http_post_once(
        {"jsonrpc": "2.0", "id": 0, "method": "tools/list"},
        timeout_seconds=53,
    )

    assert captured == {
        "url": "https://example.invalid/mcp",
        "method": "POST",
        "explicit_method": "POST",
        "data": b'{"id": 0, "jsonrpc": "2.0", "method": "tools/list"}',
        "headers": {
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
            "mcp-protocol-version": SUPPORTED_PROTOCOL_VERSIONS[0],
            "authorization": "Bearer token-value",
        },
        "timeout": 53,
    }
    assert response.status == 200
    assert response.content_type == "application/json"
    assert response.body == b'{"jsonrpc":"2.0","id":0,"result":{"ok":true}}'
    assert response.session_id == "remote-session"
    # A single post reports the id; only the handshake stores one.
    assert client._session_id is None

def test_http_post_once_defaults_missing_content_type_to_empty_string() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    headers = Message()

    class FakeResponse:
        status = 200
        unread = b"{}"
        length = 0

        def __init__(self) -> None:
            self.headers = headers

        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *_exc_info: object) -> None:
            return None

        def read1(self, size: int) -> bytes:
            piece, self.unread = self.unread[:size], self.unread[size:]
            return piece

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote", command="https://example.invalid/mcp", transport="http"),
        environ={},
        open_request=lambda *_args, **_kwargs: FakeResponse(),
    )

    response = client._http_post_once(
        {"jsonrpc": "2.0", "id": 0, "method": "tools/list"},
        timeout_seconds=1,
    )

    assert response.content_type == ""

def test_http_post_once_closes_http_error_and_reports_status() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker import upstream_http
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    closed: list[bool] = []

    class ClosingHttpError(upstream_http.urllib.error.HTTPError):
        def close(self) -> None:
            closed.append(True)
            super().close()

    def fail_http(*_args: object, **_kwargs: object) -> None:
        raise ClosingHttpError(
            "https://example.invalid/mcp",
            503,
            "unavailable",
            Message(),
            None,
        )

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote-repo", command="https://example.invalid/mcp", transport="http"),
        environ={},
        open_request=fail_http,
    )

    with pytest.raises(
        HttpUpstreamError,
        match="upstream HTTP request failed: remote-repo: status 503",
    ):
        client._http_post_once(
            {"jsonrpc": "2.0", "id": 0, "method": "tools/list"},
            timeout_seconds=1,
        )

    assert closed == [True]

def test_http_upstream_rejects_invalid_tools_and_records_health_error() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer(tools_result={"tools": {"bad": "shape"}}) as server:
        client = HttpUpstreamClient(
            UpstreamConfig(name="remote-repo", command=server.url, transport="http"),
            environ={},
        )

        with pytest.raises(HttpUpstreamError, match="upstream tools/list response invalid"):
            client.list_tools(timeout_seconds=2)

    assert client.health_snapshot() == {
        "state": "reachable",
        "pid": None,
        "cpu_percent": None,
        "memory_mb": None,
        "restarts": 0,
        "last_error": "upstream tools/list response invalid: remote-repo",
    }

def test_http_upstream_rejects_tools_list_with_non_object_items() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer(tools_result={"tools": [{"name": "ok"}, "bad"]}) as server:
        client = HttpUpstreamClient(
            UpstreamConfig(name="remote-repo", command=server.url, transport="http"),
            environ={},
        )

        with pytest.raises(HttpUpstreamError, match="upstream tools/list response invalid"):
            client.list_tools(timeout_seconds=2)

    assert client.health_snapshot()["last_error"] == (
        "upstream tools/list response invalid: remote-repo"
    )

def test_http_upstream_call_records_error_health() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer(call_error_message="bad call") as server:
        client = HttpUpstreamClient(
            UpstreamConfig(name="remote-repo", command=server.url, transport="http"),
            environ={},
        )

        with pytest.raises(HttpUpstreamError, match="bad call"):
            client.call_tool("search_repositories", {}, timeout_seconds=2)

    assert client.health_snapshot()["state"] == "reachable"
    # The upstream's own words go to the caller, not into the snapshot.
    assert client.health_snapshot()["last_error"] == "upstream returned error: remote-repo"

def test_http_upstream_rejects_notification_error_response() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer(notification_error_message="init denied") as server:
        client = HttpUpstreamClient(
            UpstreamConfig(name="remote-repo", command=server.url, transport="http"),
            environ={},
        )

        with pytest.raises(HttpUpstreamError, match="upstream notification failed: remote-repo"):
            client.list_tools(timeout_seconds=2)

def test_http_upstream_notification_error_message_includes_upstream_message() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer(notification_error_message="init denied") as server:
        client = HttpUpstreamClient(
            UpstreamConfig(name="remote-repo", command=server.url, transport="http"),
            environ={},
        )

        with pytest.raises(
            HttpUpstreamError,
            match="upstream notification failed: remote-repo: init denied",
        ):
            client.list_tools(timeout_seconds=2)

def test_http_upstream_rejects_notification_only_and_id_mismatch_responses() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    with FakeMcpHttpServer(list_notification_only=True) as notification_server:
        notification_client = HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo",
                command=notification_server.url,
                transport="http",
            ),
            environ={},
        )

        with pytest.raises(HttpUpstreamError, match="upstream returned notification only"):
            notification_client.list_tools(timeout_seconds=2)

    with FakeMcpHttpServer(list_response_id="wrong") as mismatch_server:
        mismatch_client = HttpUpstreamClient(
            UpstreamConfig(name="remote-repo", command=mismatch_server.url, transport="http"),
            environ={},
        )

        with pytest.raises(HttpUpstreamError, match="expected 1, received id='wrong'"):
            mismatch_client.list_tools(timeout_seconds=2)

def test_http_upstream_auth_header_accepts_authorization_and_rejects_ambiguous_tokens() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    direct = HttpUpstreamClient(
        UpstreamConfig(
            name="direct",
            command="https://example.invalid/mcp",
            transport="http",
            env={"AUTHORIZATION": "UNIT_AUTHORIZATION"},
        ),
        environ={"UNIT_AUTHORIZATION": "Bearer direct-token"},
    )
    ambiguous = HttpUpstreamClient(
        UpstreamConfig(
            name="ambiguous",
            command="https://example.invalid/mcp",
            transport="http",
            env={
                "FIRST_TOKEN": "UNIT_FIRST_TOKEN",
                "SECOND_TOKEN": "UNIT_SECOND_TOKEN",
            },
        ),
        environ={
            "UNIT_FIRST_TOKEN": "one",
            "UNIT_SECOND_TOKEN": "two",
        },
    )

    assert direct._headers()["Authorization"] == "Bearer direct-token"
    with pytest.raises(HttpUpstreamError, match="multiple bearer token env values"):
        ambiguous._headers()

def test_http_upstream_headers_are_exact_and_include_optional_auth_and_session() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
    from mcp_broker.upstream_http import (
        HttpUpstreamClient,
        MCP_PROTOCOL_VERSION_HEADER,
        MCP_SESSION_ID_HEADER,
    )

    client = HttpUpstreamClient(
        UpstreamConfig(
            name="remote",
            command="https://example.invalid/mcp",
            transport="http",
            env={"REMOTE_ACCESS_TOKEN": "UNIT_REMOTE_ACCESS_TOKEN"},
        ),
        environ={"UNIT_REMOTE_ACCESS_TOKEN": "access-token"},
    )

    assert client._headers() == {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        MCP_PROTOCOL_VERSION_HEADER: SUPPORTED_PROTOCOL_VERSIONS[0],
        "Authorization": "Bearer access-token",
    }

    assert client._headers("session-1") == {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        MCP_PROTOCOL_VERSION_HEADER: SUPPORTED_PROTOCOL_VERSIONS[0],
        "Authorization": "Bearer access-token",
        MCP_SESSION_ID_HEADER: "session-1",
    }

def test_http_upstream_bearer_token_sources_are_exact() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    bearer = HttpUpstreamClient(
        UpstreamConfig(
            name="remote",
            command="https://example.invalid/mcp",
            transport="http",
            env={"AUTHORIZATION": "UNIT_AUTHORIZATION"},
        ),
        environ={"UNIT_AUTHORIZATION": "Bearer direct-token"},
    )
    raw_authorization = HttpUpstreamClient(
        UpstreamConfig(
            name="remote",
            command="https://example.invalid/mcp",
            transport="http",
            env={"AUTHORIZATION": "UNIT_AUTHORIZATION"},
        ),
        environ={"UNIT_AUTHORIZATION": "raw-token"},
    )
    token = HttpUpstreamClient(
        UpstreamConfig(
            name="remote",
            command="https://example.invalid/mcp",
            transport="http",
            env={"REMOTE_TOKEN": "UNIT_REMOTE_TOKEN"},
        ),
        environ={"UNIT_REMOTE_TOKEN": "token-value"},
    )
    access_token = HttpUpstreamClient(
        UpstreamConfig(
            name="remote",
            command="https://example.invalid/mcp",
            transport="http",
            env={"REMOTE_ACCESS_TOKEN": "UNIT_REMOTE_ACCESS_TOKEN"},
        ),
        environ={"UNIT_REMOTE_ACCESS_TOKEN": "access-token-value"},
    )
    no_token = HttpUpstreamClient(
        UpstreamConfig(name="remote", command="https://example.invalid/mcp", transport="http"),
        environ={},
    )

    # Asserted through the headers the request carries, which is the contract:
    # the token function is private and its signature may move.
    assert bearer._headers()["Authorization"] == "Bearer direct-token"
    assert raw_authorization._headers()["Authorization"] == "Bearer raw-token"
    assert token._headers()["Authorization"] == "Bearer token-value"
    assert access_token._headers()["Authorization"] == "Bearer access-token-value"
    assert "Authorization" not in no_token._headers()

def test_http_upstream_jsonrpc_payload_contract() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote", command="https://example.invalid/mcp", transport="http"),
        environ={},
    )

    first_id, first_payload = client._jsonrpc_payload("tools/list", None)
    second_id, second_payload = client._jsonrpc_payload("tools/call", {"name": "echo"})
    third_id, third_payload = client._jsonrpc_payload("tools/list", None)

    assert first_id == 0
    assert first_payload == {"jsonrpc": "2.0", "id": 0, "method": "tools/list"}
    assert second_id == 1
    assert second_payload == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "echo"},
    }
    assert third_id == 2
    assert third_payload == {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}

def test_http_upstream_result_validation_rejects_missing_result_and_id_mismatch() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError

    client = HttpUpstreamClient(
        UpstreamConfig(name="remote-repo", command="https://example.invalid/mcp", transport="http"),
        environ={},
    )

    with pytest.raises(HttpUpstreamError, match="upstream response missing result"):
        client._result_from_response({"jsonrpc": "2.0", "id": 0, "result": []}, 0)
    with pytest.raises(
        HttpUpstreamError,
        match="expected 0, received id='wrong', method='tools/list'",
    ):
        client._result_from_response(
            {
                "jsonrpc": "2.0",
                "id": "wrong",
                "method": "tools/list",
                "result": {},
            },
            0,
        )

@pytest.mark.error_simulation
def test_http_upstream_maps_urlopen_timeout_and_url_errors() -> None:
    from mcp_broker.config import UpstreamConfig
    from mcp_broker import upstream_http
    from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError, HttpUpstreamTimeout

    def client_raising(raised: BaseException) -> HttpUpstreamClient:
        def open_request(*_args: object, **_kwargs: object) -> None:
            raise raised

        return HttpUpstreamClient(
            UpstreamConfig(
                name="remote-repo", command="https://example.invalid/mcp", transport="http"
            ),
            environ={},
            open_request=open_request,
        )

    for raised in (
        TimeoutError("slow"),
        upstream_http.urllib.error.URLError(TimeoutError("slow")),
    ):
        with pytest.raises(HttpUpstreamTimeout, match="upstream timed out: remote-repo"):
            client_raising(raised)._http_post(
                {"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, timeout_seconds=1
            )

    with pytest.raises(HttpUpstreamError, match="dns failed"):
        client_raising(upstream_http.urllib.error.URLError("dns failed"))._http_post(
            {"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, timeout_seconds=1
        )


def test_open_passes_the_callers_timeout_to_the_opener() -> None:
    """The only behaviour `_open` has is forwarding; a dropped or None timeout
    makes every call wait on the socket default instead of the configured one."""
    import urllib.request

    from mcp_broker.upstream_http import _open

    class RecordingOpener:
        def __init__(self) -> None:
            self.calls: list[tuple[urllib.request.Request, int]] = []

        def open(self, request: urllib.request.Request, *, timeout: int) -> object:
            self.calls.append((request, timeout))
            return object()

    opener = RecordingOpener()
    request = urllib.request.Request("https://example.invalid/mcp", method="POST")

    response = _open(request, timeout=7, opener=opener)

    assert response is not None
    assert opener.calls == [(request, 7)]


def test_open_defaults_to_the_module_opener() -> None:
    """With no opener passed, `_open` sends the request through its own.

    What that opener does with a redirect is pinned at the client level; the
    claim here is only that the default path reaches the server with no opener
    handed in.
    """
    import urllib.request

    from mcp_broker.upstream_http import _open

    with FakeMcpHttpServer() as server:
        body = json.dumps(
            {"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": {}},
        ).encode()
        request = urllib.request.Request(server.url, data=body, method="POST")

        response = _open(request, timeout=2)
        response.close()

    assert server.records, "the default opener sent nothing"

