"""JSON-RPC over MCP Streamable HTTP for remote upstreams."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from http.client import IncompleteRead
import itertools
import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from mcp_broker import __version__
from mcp_broker.config import UpstreamConfig
from mcp_broker.config_keys import BROKER_OWNED_HEADER_NAMES, HTTP_HEADER_NAME_PATTERN
from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
from mcp_broker.request_metadata import broker_request_metadata


MCP_PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"
MCP_SESSION_ID_HEADER = "Mcp-Session-Id"
CONTENT_TYPE_HEADER = "Content-Type"
RETRYABLE_HTTP_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
# A tool may have acted before a 500 or a gateway error came back, so a call is
# sent again only when the upstream says it did not take the request.
TOOL_CALL_RETRYABLE_STATUS_CODES = frozenset({429, 503})
# A call may spend this many request timeouts in total: the handshake, its
# notification and the request. Reopening an expired session spends from the
# same allowance, so it cannot multiply how long a caller waits.
CALL_BUDGET_STEPS = 3
READ_PIECE_BYTES = 64 * 1024


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse a redirect instead of following it with the credentials attached.

    urllib's default handler strips only Content-Length and Content-Type, so a
    3xx would carry the bearer and every configured header (an Access client
    secret among them) to whatever host the Location names. A Streamable HTTP
    endpoint answers where it is configured; a redirect means the URL is wrong.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        # urllib does not close the response itself when this raises, and the
        # socket would sit open until the garbage collector takes it.
        fp.close()
        raise urllib.error.URLError(
            f"upstream redirected to {newurl}; the configured URL must be the endpoint"
        )


# One opener for every client: the redirect handler is the only difference from
# the default, and installing it here keeps a plain `urlopen` out of this path.
_HTTP_OPENER = urllib.request.build_opener(_RefuseRedirects)


def _open(
    request: urllib.request.Request,
    *,
    timeout: float,
    opener: Any | None = None,
) -> Any:
    """Send one request, so the network boundary is a name the tests can stand in for.

    The opener is a parameter as well as a module global: the one behaviour here
    is that the caller's timeout reaches the request, and a test can only prove
    that by handing in an opener that records what it was asked to do.
    """
    return (_HTTP_OPENER if opener is None else opener).open(request, timeout=timeout)


class HttpUpstreamError(Exception):
    """Raised when a remote HTTP upstream cannot complete a JSON-RPC call."""


class HttpUpstreamTimeout(HttpUpstreamError):
    """Raised when a remote HTTP upstream does not respond before the deadline."""


class HttpSessionExpired(HttpUpstreamError):
    """Raised when the upstream no longer knows the session a request carried."""

    def __init__(self, message: str, session_id: str) -> None:
        super().__init__(message)
        self.session_id = session_id


class HttpUpstreamClient:
    def __init__(
        self,
        upstream: UpstreamConfig,
        *,
        environ: Mapping[str, str] | None = None,
        open_request: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.upstream = upstream
        self._environ = os.environ if environ is None else environ
        # The request boundary is injected rather than reached through the
        # module: a test that stands in for the network then hands this client
        # its own opener, instead of patching a global that every other client
        # in the same run would see.
        self._open_request = _open if open_request is None else open_request
        # Under the interpreter lock, next() on a count is one step, so callers
        # never share an id. A free-threaded build would need a lock here.
        self._request_ids = itertools.count()
        self._initialized = False
        self._session_id: str | None = None
        # One client serves every caller of its upstream. The handshake holds
        # this lock, and a caller takes it only to be handed the session its
        # request will carry, so nothing is sent between two sessions.
        self._session_lock = threading.Lock()
        self._clock = clock
        # Each caller's deadline is its own: one client serves many threads.
        self._call = threading.local()
        self._last_error: str | None = None

    def list_tools(self, *, timeout_seconds: int) -> list[dict[str, Any]]:
        try:
            result = self._jsonrpc_request(
                "tools/list",
                None,
                timeout_seconds=timeout_seconds,
            )
            tools = result.get("tools")
            if not isinstance(tools, list) or not all(
                isinstance(tool, dict) for tool in tools
            ):
                raise HttpUpstreamError(
                    f"upstream tools/list response invalid: {self.upstream.name}"
                )
        except Exception as exc:
            self._last_error = str(exc)
            raise
        self._last_error = None
        return tools

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"name": tool_name, "arguments": arguments}
        # Only broker-owned fields; caller _meta is never forwarded over HTTP.
        request_meta = broker_request_metadata()
        if request_meta:
            params["_meta"] = request_meta
        try:
            result = self._jsonrpc_request(
                "tools/call",
                params,
                timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            self._last_error = str(exc)
            raise
        self._last_error = None
        return result

    def health_snapshot(self) -> dict[str, object]:
        return {
            "state": "reachable" if self._initialized else "configured",
            "pid": None,
            "cpu_percent": None,
            "memory_mb": None,
            "restarts": 0,
            "last_error": self._last_error,
        }

    def _jsonrpc_request(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        with self._call_budget(timeout_seconds):
            session_id = self._ensure_session(timeout_seconds=timeout_seconds)
            try:
                return self._send_request(
                    method, params, timeout_seconds=timeout_seconds, session_id=session_id
                )
            except HttpSessionExpired as exc:
                # The upstream restarted and never ran the request, so it is safe
                # to send once more. A second refusal is reported to the caller.
                session_id = self._ensure_session(
                    timeout_seconds=timeout_seconds,
                    expired_session_id=exc.session_id,
                )
                return self._send_request(
                    method, params, timeout_seconds=timeout_seconds, session_id=session_id
                )

    @contextmanager
    def _call_budget(self, timeout_seconds: int) -> Iterator[None]:
        health = self.upstream.health
        # One step is a request with every retry and backoff it is configured for.
        step = timeout_seconds * (health.http_retry_attempts + 1) + (
            health.http_retry_backoff_seconds * health.http_retry_attempts
        )
        self._call.deadline = self._clock() + step * CALL_BUDGET_STEPS
        try:
            yield
        finally:
            self._call.deadline = None

    def _step_timeout(self, timeout_seconds: int) -> float:
        """The step's own timeout, cut to what is left of this call's allowance."""
        deadline = getattr(self._call, "deadline", None)
        if deadline is None:
            return timeout_seconds
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise HttpUpstreamTimeout(f"upstream timed out: {self.upstream.name}")
        return min(timeout_seconds, remaining)

    def _ensure_session(
        self,
        *,
        timeout_seconds: int,
        expired_session_id: str | None = None,
    ) -> str | None:
        # The wait for the lock is bounded, so callers queued behind a hung
        # handshake each give up after their own timeout instead of taking turns
        # at it. The handshake and the request are timed separately.
        if not self._session_lock.acquire(timeout=self._step_timeout(timeout_seconds)):
            raise HttpUpstreamTimeout(f"upstream timed out: {self.upstream.name}")
        try:
            # Another caller may already have replaced the expired session.
            current = expired_session_id is None or expired_session_id != self._session_id
            # An expired session stays unusable even if reopening it fails.
            self._initialized = self._initialized and current
            if not self._initialized:
                self._initialize(timeout_seconds=timeout_seconds)
            return self._session_id
        finally:
            self._session_lock.release()

    def _send_request(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout_seconds: int,
        session_id: str | None,
    ) -> dict[str, Any]:
        request_id, payload = self._jsonrpc_payload(method, params)
        response, _ = self._post_jsonrpc(
            payload,
            timeout_seconds=timeout_seconds,
            expected_id=request_id,
            session_id=session_id,
        )
        return self._result_from_response(response, request_id)

    def _initialize(self, *, timeout_seconds: int) -> None:
        request_id, payload = self._jsonrpc_payload(
            "initialize",
            {
                "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
                "capabilities": {},
                "clientInfo": {"name": "mcp-broker", "version": __version__},
            },
        )
        # No session id: a new session is asked for without an earlier one.
        response, session_id = self._post_jsonrpc(
            payload, timeout_seconds=timeout_seconds, expected_id=request_id
        )
        self._result_from_response(response, request_id)
        self._post_notification(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            timeout_seconds=timeout_seconds,
            session_id=session_id,
        )
        # Stored only once the whole handshake has succeeded.
        self._session_id = session_id
        self._initialized = True

    def _jsonrpc_payload(
        self,
        method: str,
        params: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        request_id = next(self._request_ids)
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        return request_id, payload

    def _post_notification(
        self,
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        session_id: str | None = None,
    ) -> None:
        response = self._http_post(
            payload, timeout_seconds=timeout_seconds, session_id=session_id
        )
        if not response.body:
            return
        parsed = _parse_http_response_body(response, self.upstream.name)
        error = parsed.get("error")
        if isinstance(error, dict):
            raise HttpUpstreamError(
                f"upstream notification failed: {self.upstream.name}: {error.get('message')}"
            )

    def _post_jsonrpc(
        self,
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        expected_id: int,
        session_id: str | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        """The matching reply, and the session id the upstream sent with it."""
        response = self._http_post(
            payload, timeout_seconds=timeout_seconds, session_id=session_id
        )
        parsed = _parse_http_response_body(response, self.upstream.name)
        if _is_jsonrpc_notification(parsed):
            raise HttpUpstreamError(f"upstream returned notification only: {self.upstream.name}")
        if parsed.get("id") != expected_id:
            raise HttpUpstreamError(
                f"upstream response id mismatch: {self.upstream.name}: "
                f"expected {expected_id}, received {_response_identity(parsed)}"
            )
        return parsed, response.session_id

    def _http_post(
        self,
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        session_id: str | None = None,
    ) -> "_HttpResponse":
        attempts_remaining = self.upstream.health.http_retry_attempts
        retryable = RETRYABLE_HTTP_STATUS_CODES
        if payload.get("method") == "tools/call":
            retryable = TOOL_CALL_RETRYABLE_STATUS_CODES
        while True:
            try:
                return self._http_post_once(
                    payload, timeout_seconds=timeout_seconds, session_id=session_id
                )
            except HttpUpstreamError as exc:
                if not _is_retryable_http_error(exc, retryable) or attempts_remaining <= 0:
                    raise
                attempts_remaining -= 1
                if self.upstream.health.http_retry_backoff_seconds:
                    backoff = self.upstream.health.http_retry_backoff_seconds
                    _retry_wait(self._step_timeout(backoff))

    def _http_post_once(
        self,
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        session_id: str | None = None,
    ) -> "_HttpResponse":
        headers = self._headers(session_id)
        body = json.dumps(payload, sort_keys=True).encode()
        request = urllib.request.Request(
            self.upstream.command,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with self._open_request(
                request, timeout=self._step_timeout(timeout_seconds)
            ) as response:
                response_body = self._read_body(response, timeout_seconds)
                return _HttpResponse(
                    status=response.status,
                    content_type=response.headers.get(CONTENT_TYPE_HEADER, ""),
                    body=response_body,
                    session_id=response.headers.get(MCP_SESSION_ID_HEADER) or None,
                )
        except urllib.error.HTTPError as exc:
            status_code = exc.code
            exc.close()
            message = f"upstream HTTP request failed: {self.upstream.name}: status {status_code}"
            if status_code == 404 and session_id is not None:
                raise HttpSessionExpired(message, session_id) from exc
            raise HttpUpstreamError(message) from exc
        except IncompleteRead as exc:
            raise HttpUpstreamError(
                f"upstream response cut short: {self.upstream.name}"
            ) from exc
        except TimeoutError as exc:
            raise HttpUpstreamTimeout(f"upstream timed out: {self.upstream.name}") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise HttpUpstreamTimeout(f"upstream timed out: {self.upstream.name}") from exc
            raise HttpUpstreamError(
                f"upstream HTTP request failed: {self.upstream.name}: {exc.reason}"
            ) from exc

    def _read_body(self, response: Any, timeout_seconds: int) -> bytes:
        """The whole body, read a piece at a time within the call's allowance.

        The socket timeout bounds one wait for data, so a single `read()` lets a
        body that keeps trickling in outlast the call.
        """
        pieces: list[bytes] = []
        while True:
            piece = response.read1(READ_PIECE_BYTES)
            if not piece:
                break
            pieces.append(piece)
            # A body that is all here is kept, however late; waiting for more
            # of one is what the allowance stops.
            if response.length != 0:
                self._step_timeout(timeout_seconds)
        body = b"".join(pieces)
        # read1 ends quietly when the connection closes early; read() does not.
        if response.length:
            raise IncompleteRead(body, response.length)
        return body

    def _headers(self, session_id: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            CONTENT_TYPE_HEADER: "application/json",
            MCP_PROTOCOL_VERSION_HEADER: SUPPORTED_PROTOCOL_VERSIONS[0],
        }
        resolved = self._resolved_environment()
        token = self._bearer_token(resolved)
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        headers.update(self._configured_headers(resolved))
        if session_id:
            headers[MCP_SESSION_ID_HEADER] = session_id
        return headers

    def _resolved_environment(self) -> dict[str, str]:
        try:
            return self.upstream.resolve_environment(self._environ)
        except ValueError as exc:
            raise HttpUpstreamError(str(exc)) from exc

    def _configured_headers(self, resolved: Mapping[str, str]) -> dict[str, str]:
        """The upstream's own headers, each read from its configured env value.

        A value carrying CR or LF would split one header into two, so it is
        refused rather than sent: the value comes from a secret store, and a
        store is still not a place to trust blindly.
        """
        headers: dict[str, str] = {}
        spellings: dict[str, str] = {}
        for header_name, env_name in self.upstream.http_headers.items():
            # The config parse refuses all of these, but an upstream can also
            # be built directly, and the wire is where a bad name does damage.
            lowered = header_name.lower()
            if lowered in spellings:
                raise HttpUpstreamError(
                    f"header {header_name} and {spellings[lowered]} for upstream "
                    f"{self.upstream.name} differ only in case; the request "
                    "library would keep one and drop the other"
                )
            spellings[lowered] = header_name
            if not HTTP_HEADER_NAME_PATTERN.fullmatch(header_name):
                raise HttpUpstreamError(
                    f"header name for upstream {self.upstream.name} is not an "
                    f"HTTP token: {header_name!r}"
                )
            if lowered in BROKER_OWNED_HEADER_NAMES:
                raise HttpUpstreamError(
                    f"header for upstream {self.upstream.name} is set by the "
                    f"broker: {header_name}"
                )
            value = resolved.get(env_name)
            if value is None:
                raise HttpUpstreamError(
                    f"missing header value for upstream {self.upstream.name}: "
                    f"{header_name} needs {env_name}"
                )
            if "\r" in value or "\n" in value:
                raise HttpUpstreamError(
                    f"header value for upstream {self.upstream.name} contains a line break: "
                    f"{header_name}"
                )
            headers[header_name] = value
        return headers

    def _bearer_token(self, resolved: Mapping[str, str]) -> str | None:
        """The bearer token, from AUTHORIZATION or the one target ending in _TOKEN.

        A target that feeds a configured header is never a token source. Naming
        an Access secret `..._TOKEN` would otherwise send it twice, once as its
        own header and once as the bearer, and a second such target would make
        every call fail as ambiguous. A configured `Authorization` header means
        the upstream owns that header outright.
        """
        if "authorization" in {name.lower() for name in self.upstream.http_headers}:
            return None
        header_sources = set(self.upstream.http_headers.values())
        if "AUTHORIZATION" in resolved and "AUTHORIZATION" not in header_sources:
            return self._checked_token(resolved["AUTHORIZATION"].removeprefix("Bearer "))
        token_values = [
            value
            for target_name, value in resolved.items()
            if target_name.endswith("_TOKEN") and target_name not in header_sources
        ]
        if not token_values:
            return None
        if len(token_values) > 1:
            raise HttpUpstreamError(
                f"multiple bearer token env values configured for upstream {self.upstream.name}"
            )
        return self._checked_token(token_values[0])

    def _checked_token(self, token: str) -> str:
        """Refuse a token carrying CR or LF, the same as any configured header.

        `http.client` would raise a bare ValueError on it, outside the error
        type every caller handles.
        """
        if "\r" in token or "\n" in token:
            raise HttpUpstreamError(
                f"bearer token for upstream {self.upstream.name} contains a line break"
            )
        return token

    def _result_from_response(
        self,
        response: dict[str, Any],
        request_id: int,
    ) -> dict[str, Any]:
        error = response.get("error")
        if isinstance(error, dict):
            raise HttpUpstreamError(
                f"upstream returned error: {self.upstream.name}: {error.get('message')}"
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise HttpUpstreamError(f"upstream response missing result: {self.upstream.name}")
        if response.get("id") != request_id:
            raise HttpUpstreamError(
                f"upstream response id mismatch: {self.upstream.name}: "
                f"expected {request_id}, received {_response_identity(response)}"
            )
        return result


class _HttpResponse:
    def __init__(
        self,
        *,
        status: int,
        content_type: str,
        body: bytes,
        session_id: str | None = None,
    ) -> None:
        self.status = status
        self.content_type = content_type
        self.body = body
        self.session_id = session_id


def _parse_http_response_body(response: _HttpResponse, upstream_name: str) -> dict[str, Any]:
    if response.status == 202 and not response.body:
        raise HttpUpstreamError(f"upstream response missing result: {upstream_name}")
    if not response.body:
        raise HttpUpstreamError(f"upstream response missing body: {upstream_name}")
    if response.content_type.lower().startswith("text/event-stream"):
        return _parse_sse_response(response.body, upstream_name)
    loaded = json.loads(response.body.decode())
    if not isinstance(loaded, dict):
        raise HttpUpstreamError(f"upstream response must be an object: {upstream_name}")
    return loaded


def _parse_sse_response(body: bytes, upstream_name: str) -> dict[str, Any]:
    data_lines: list[str] = []
    for line in body.decode().splitlines():
        if line.startswith("data:"):
            data_lines.append(line.removeprefix("data:").strip())
        if not line and data_lines:
            loaded = json.loads("\n".join(data_lines))
            if not isinstance(loaded, dict):
                raise HttpUpstreamError(f"upstream response must be an object: {upstream_name}")
            return loaded
    if data_lines:
        loaded = json.loads("\n".join(data_lines))
        if isinstance(loaded, dict):
            return loaded
    raise HttpUpstreamError(f"upstream SSE response missing data: {upstream_name}")


def _is_jsonrpc_notification(message: dict[str, Any]) -> bool:
    return "id" not in message and isinstance(message.get("method"), str)


def _response_identity(message: dict[str, Any]) -> str:
    parts = [f"id={message.get('id')!r}"]
    method = message.get("method")
    if isinstance(method, str):
        parts.append(f"method={method!r}")
    return ", ".join(parts)


def _is_retryable_http_error(
    error: HttpUpstreamError,
    status_codes: frozenset[int] = RETRYABLE_HTTP_STATUS_CODES,
) -> bool:
    message = str(error)
    for status_code in status_codes:
        if f"status {status_code}" in message:
            return True
    return False


def _retry_wait(backoff_seconds: float) -> None:
    threading.Event().wait(backoff_seconds)
