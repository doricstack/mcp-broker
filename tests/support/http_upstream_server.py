"""A Streamable HTTP MCP endpoint on a loopback port, steered by the test.

It is a real `ThreadingHTTPServer`: the client under test opens real sockets to
it. The test decides what it answers (a status for a request, the session id it
issues) and when (a hold keeps the requests for one method unanswered until the
test lets them go). An ordering between callers is produced here, by the
server, and never by reaching into the client.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any

from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
from mcp_broker.upstream_http import CONTENT_TYPE_HEADER, MCP_SESSION_ID_HEADER


# A held request is let go by the test; this only bounds a test that forgot to.
HOLD_LIMIT_SECONDS = 30
TOOLS = [{"name": "search_repositories", "description": "Search repositories"}]
CALL_RESULT = {"content": [{"type": "text", "text": "repo result"}]}


class Hold:
    """Requests for one method wait here, unanswered, until the test lets them go."""

    def __init__(self) -> None:
        self._arrivals = 0
        self._changed = threading.Condition()
        self._released = threading.Event()

    def wait_for(self, requests: int, *, timeout: float) -> bool:
        """Whether that many requests arrived since the hold was placed."""
        with self._changed:
            return self._changed.wait_for(lambda: self._arrivals >= requests, timeout)

    def release(self) -> None:
        self._released.set()

    def keep(self) -> None:
        with self._changed:
            self._arrivals += 1
            self._changed.notify_all()
        self._released.wait(HOLD_LIMIT_SECONDS)


class HttpUpstreamServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, *, session_id_format: str | None = "session-{}") -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        # None issues no session id; an empty format issues an empty one.
        self.session_id_format = session_id_format
        # The statuses the next requests for a method are answered with, in order.
        self.statuses: dict[str, list[int]] = {}
        self.records: list[dict[str, Any]] = []
        self._holds: dict[str, Hold] = {}
        self._sessions_issued = 0
        self._state_lock = threading.Lock()
        # A short poll, so closing the server does not add half a second a test.
        self._thread = threading.Thread(
            target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/mcp"

    def __enter__(self) -> "HttpUpstreamServer":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        for hold in list(self._holds.values()):
            hold.release()
        self.shutdown()
        self._thread.join(timeout=5)
        self.server_close()

    def hold(self, method: str) -> Hold:
        """Keep every request for this method unanswered until the hold is released."""
        hold = Hold()
        with self._state_lock:
            self._holds[method] = hold
        return hold

    def held(self, method: str) -> Hold | None:
        with self._state_lock:
            return self._holds.get(method)

    def next_status(self, method: str) -> int:
        with self._state_lock:
            queued = self.statuses.get(method)
            return queued.pop(0) if queued else 200

    def next_session_id(self) -> str | None:
        if self.session_id_format is None:
            return None
        with self._state_lock:
            # A real server never issues the same id twice.
            self._sessions_issued += 1
            return self.session_id_format.format(self._sessions_issued)


class _Handler(BaseHTTPRequestHandler):
    server: HttpUpstreamServer

    def do_POST(self) -> None:
        self.close_connection = True
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length))
        method = str(payload.get("method"))
        self.server.records.append(
            {"method": method, "payload": payload, "headers": dict(self.headers)}
        )
        hold = self.server.held(method)
        if hold is not None:
            hold.keep()
        try:
            self._answer(method, payload, self.server.next_status(method))
        except (BrokenPipeError, ConnectionResetError):
            # The client gave up on a held request, which a test asks for.
            return

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _answer(self, method: str, payload: dict[str, Any], status: int) -> None:
        if status != 200:
            self._send(status, b"refused")
        elif method == "initialize":
            result = {
                "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
                "capabilities": {},
                "serverInfo": {"name": "loopback-upstream", "version": "1.0.0"},
            }
            self._send_result(payload, result, session_id=self.server.next_session_id())
        elif method == "notifications/initialized":
            self._send(202, b"")
        elif method == "tools/list":
            self._send_result(payload, {"tools": TOOLS})
        elif method == "tools/call":
            self._send_result(payload, CALL_RESULT)
        else:
            self._send(400, b"unknown method")

    def _send_result(
        self,
        payload: dict[str, Any],
        result: dict[str, Any],
        *,
        session_id: str | None = None,
    ) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result})
        self._send(200, body.encode(), session_id=session_id)

    def _send(self, status: int, body: bytes, *, session_id: str | None = None) -> None:
        self.send_response(status)
        self.send_header(CONTENT_TYPE_HEADER, "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if session_id is not None:
            self.send_header(MCP_SESSION_ID_HEADER, session_id)
        self.end_headers()
        self.wfile.write(body)
