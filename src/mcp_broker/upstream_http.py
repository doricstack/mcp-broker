"""JSON-RPC over MCP Streamable HTTP for remote upstreams."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
import http.client
from http.client import HTTPException, IncompleteRead
import itertools
import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from typing import Any, NoReturn

from mcp_broker import __version__
from mcp_broker.config import STATELESS_TAG, UpstreamConfig
from mcp_broker.config_keys import BROKER_OWNED_HEADER_NAMES, HTTP_HEADER_NAME_PATTERN
from mcp_broker.error_text import bounded_error_text
from mcp_broker.protocol import SUPPORTED_PROTOCOL_VERSIONS
from mcp_broker.request_metadata import broker_request_metadata
from mcp_broker.upstream_process import UpstreamEventLogger


MCP_PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"
MCP_SESSION_ID_HEADER = "Mcp-Session-Id"
CONTENT_TYPE_HEADER = "Content-Type"
# A Cloudflare tunnel answers 530 when it cannot reach the origin. 530 is not a
# registered status, and nothing in the answer proves which side wrote it: an
# origin can send the same status and the very body the tunnel sends, after it
# acted. So a 530 is resent only for a request that is safe to send twice.
TUNNEL_DOWN_STATUS_CODE = 530
# A request that only reads may be sent again after any of these.
RETRYABLE_HTTP_STATUS_CODES = frozenset({429, 500, 502, 503, 504, TUNNEL_DOWN_STATUS_CODE})
# A tool may have acted before an error came back, so a tool call is sent again
# only after a 429: a rate limiter turns a request away before the tool runs. A
# 503 can come from a worker timeout in front of a tool that runs on.
TOOL_CALL_RETRYABLE_STATUS_CODES = frozenset({429})
# A read-only upstream tagged stateless loses nothing when a call is sent twice,
# so a 503, a bad gateway or a tunnel's 530 is sent again too. A 500
# is the tool's own answer, and a 504 means the origin is already slow: sending
# the call again adds to its load.
STATELESS_TOOL_CALL_RETRYABLE_STATUS_CODES = TOOL_CALL_RETRYABLE_STATUS_CODES | {
    502,
    503,
    TUNNEL_DOWN_STATUS_CODE,
}
# A call may spend this many request timeouts in total: the handshake, its
# notification and the request. Reopening an expired session spends from the
# same allowance, so it cannot multiply how long a caller waits.
CALL_BUDGET_STEPS = 3
READ_PIECE_BYTES = 64 * 1024
# Header names are matched without regard to case, so the spelling here is the
# only one: a lookup by any other would find the same header.
_LOCATION_HEADER = "Location"


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse a redirect instead of following it with the credentials attached.

    urllib's default handler strips only Content-Length and Content-Type, so a
    3xx would carry the bearer and every configured header (an Access client
    secret among them) to whatever host the Location names. A Streamable HTTP
    endpoint answers where it is configured; a redirect means the URL is wrong.

    The refusal takes every redirect status at urllib's entry point, before
    urllib parses the Location: a Location it cannot parse raised there, past
    the refusal and with the response left open.
    """

    def _refuse(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> NoReturn:
        location = headers.get(_LOCATION_HEADER)
        # urllib does not close the response itself when this raises, and the
        # socket would sit open until the garbage collector takes it.
        fp.close()
        target = f"to {location}" if location else "without a Location"
        raise _RedirectRefused(
            f"upstream redirected {target}; the configured URL must be the endpoint"
        )

    http_error_301 = http_error_302 = http_error_303 = _refuse
    http_error_307 = http_error_308 = _refuse


class _RedirectRefused(urllib.error.URLError):
    """A redirect the broker would not follow; its reason holds the upstream's Location."""


class _OutgoingRequest(urllib.request.Request):
    """A POST that is told, through `on_sent`, once it has been written.

    `on_sent` None asks for no report: the send-marking connection skips it."""

    def __init__(
        self,
        url: str,
        *,
        data: bytes,
        headers: dict[str, str],
        on_sent: Callable[[], None] | None,
    ) -> None:
        super().__init__(url, data=data, headers=headers, method="POST")
        self.on_sent = on_sent


class _SendMarkingHTTPConnection(http.client.HTTPConnection):
    """A connection that reports once a whole request has been written to it.

    `endheaders` opens the connection when it is not open yet, then writes the
    request line, the headers and the body. A refused or timed-out connect
    raises before anything is written, and a failure reading the answer comes
    after the report. A proxy's CONNECT is written through `send`, so it is
    not taken for the request.
    """

    def __init__(
        self, *args: Any, on_sent: Callable[[], None] | None = None, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._on_sent = on_sent

    def endheaders(self, *args: Any, **kwargs: Any) -> None:
        # http.client always says whether to chunk the body; that and the body
        # pass through as it gave them.
        super().endheaders(*args, **kwargs)
        if self._on_sent is not None:
            self._on_sent()


class _SendMarkingHTTPSConnection(_SendMarkingHTTPConnection, http.client.HTTPSConnection):
    """The same report over TLS; the handshake is part of the connect."""


class _OpensSendMarkingConnections:
    """Opens each request on a connection that reports, to the request's
    `on_sent`, once the request is written. A request without one is sent the
    same way, unreported. The HTTPS handler's connection arguments, its TLS
    context among them, pass through."""

    connection_class: type[_SendMarkingHTTPConnection]

    def do_open(self, http_class: Any, req: urllib.request.Request, **conn_args: Any) -> Any:
        on_sent = getattr(req, "on_sent", None)
        opened = super().do_open  # type: ignore[misc]
        return opened(self.connection_class, req, on_sent=on_sent, **conn_args)


class _SendMarkingHTTPHandler(_OpensSendMarkingConnections, urllib.request.HTTPHandler):
    connection_class = _SendMarkingHTTPConnection


class _SendMarkingHTTPSHandler(_OpensSendMarkingConnections, urllib.request.HTTPSHandler):
    connection_class = _SendMarkingHTTPSConnection


def _build_opener(context: ssl.SSLContext | None = None) -> urllib.request.OpenerDirector:
    """An opener that refuses redirects and reports when a request was written.

    The TLS context is a parameter so a test can trust its own loopback
    certificate; None is urllib's default verification.
    """
    return urllib.request.build_opener(
        _RefuseRedirects,
        _SendMarkingHTTPHandler,
        _SendMarkingHTTPSHandler(context=context),
    )


# One opener for every client, so a plain `urlopen` stays out of this path.
_HTTP_OPENER = _build_opener()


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
    """Raised when a remote HTTP upstream cannot complete a JSON-RPC call.

    `status_code` is the HTTP status the upstream answered with, when there was
    one, and `connection_lost` is set when the connection ended before a whole
    answer came.
    `log_text` is the part the broker wrote itself, for the log and the status
    snapshot; the caller gets the whole message, the upstream's words included.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        connection_lost: bool = False,
        log_text: str | None = None,
    ) -> None:
        super().__init__(message)
        self.log_text = message if log_text is None else log_text
        self.status_code = status_code
        self.connection_lost = connection_lost


class HttpUpstreamTimeout(HttpUpstreamError):
    """Raised when a remote HTTP upstream does not respond before the deadline.

    `after` names the failure a retry was waiting out when time ran out, such
    as "status 404" for a session being reopened; None for a first send.
    """

    after: str | None = None


class HttpSessionExpired(HttpUpstreamError):
    """Raised when the upstream no longer knows the session a request carried."""

    def __init__(self, message: str, session_id: str) -> None:
        super().__init__(message, status_code=404)
        self.session_id = session_id


class HttpUpstreamClient:
    def __init__(
        self,
        upstream: UpstreamConfig,
        *,
        environ: Mapping[str, str] | None = None,
        open_request: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        event_logger: UpstreamEventLogger | None = None,
    ) -> None:
        self.upstream = upstream
        # Retries are invisible to the caller, so they are logged here.
        self._event_logger = event_logger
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
        # Sessions a caller found expired and did not reopen itself. The mark
        # has its own lock, never held across a request, so it is never lost
        # to a caller holding the session lock and never waits on a handshake.
        self._expired_session_ids: set[str] = set()
        self._expired_lock = threading.Lock()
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
            self._last_error = bounded_error_text(exc)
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
            self._last_error = bounded_error_text(exc)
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
                if not self._safe_to_send_twice({"method": method}):
                    # A 404 is the upstream's own answer: nothing in it proves the
                    # call did not run, so a call that may act is not sent again.
                    # The next call opens a new session.
                    self._drop_session(exc.session_id)
                    raise HttpUpstreamError(
                        f"upstream HTTP request failed: {self.upstream.name}: "
                        "status 404 (session expired; not sent again)",
                        status_code=exc.status_code,
                    ) from exc
                # The upstream forgot the session; the request is safe to send once
                # more on a new one. A second refusal is reported to the caller.
                try:
                    session_id = self._ensure_session(
                        timeout_seconds=timeout_seconds,
                        expired_session_id=exc.session_id,
                    )
                    # Put on record once the resend has been written.
                    self._call.pending_retry = {
                        "method": method,
                        "status": exc.status_code,
                        "attempt": 1,
                        "attempts": 1,
                        "reason": "session_expired",
                    }
                    return self._send_request(
                        method, params, timeout_seconds=timeout_seconds, session_id=session_id
                    )
                except HttpUpstreamTimeout as timeout:
                    # One that already names a later failure keeps it.
                    if timeout.status_code is not None or timeout.connection_lost:
                        raise
                    expired = HttpUpstreamTimeout(
                        f"{timeout} after status {exc.status_code} (session expired)",
                        status_code=exc.status_code,
                    )
                    expired.after = f"status {exc.status_code} (session expired)"
                    raise expired from timeout

    @contextmanager
    def _call_budget(self, timeout_seconds: int) -> Iterator[None]:
        health = self.upstream.health
        # One step is a request with every retry and backoff it is configured for.
        step = timeout_seconds * (health.http_retry_attempts + 1) + (
            health.http_retry_backoff_seconds * health.http_retry_attempts
        )
        self._call.deadline = self._clock() + step * CALL_BUDGET_STEPS
        self._call.pending_retry = None
        try:
            yield
        finally:
            self._call.deadline = None
            # A retry whose resend never went out is not put on record.
            self._call.pending_retry = None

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
            with self._expired_lock:
                dropped = self._session_id in self._expired_session_ids
            # An expired session stays unusable even if reopening it fails.
            self._initialized = self._initialized and current and not dropped
            if not self._initialized:
                self._initialize(timeout_seconds=timeout_seconds)
            return self._session_id
        finally:
            self._session_lock.release()

    def _drop_session(self, session_id: str) -> None:
        """Mark an expired session unusable so the next call opens a new one.

        The session lock is not taken: a handshake can hold it for a whole
        request timeout, and the caller that found the session gone is already
        failing. The next caller to be handed a session reads the mark.
        """
        with self._expired_lock:
            self._expired_session_ids.add(session_id)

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
        # Every session marked expired is now behind the new one.
        with self._expired_lock:
            self._expired_session_ids.clear()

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
                f"upstream notification failed: {self.upstream.name}: {error.get('message')}",
                log_text=f"upstream notification failed: {self.upstream.name}",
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
                f"expected {expected_id}, received {_response_identity(parsed)}",
                log_text=f"upstream response id mismatch: {self.upstream.name}",
            )
        return parsed, response.session_id

    def _http_post(
        self,
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        session_id: str | None = None,
    ) -> "_HttpResponse":
        health = self.upstream.health
        retryable = self._retryable_status_codes(payload)
        attempt = 0
        previous: HttpUpstreamError | None = None
        # A retry is put on record once its resend has been written to a
        # connected socket, so the record never claims a send the time ran out
        # for or a connection that was refused, and writing it cannot spend the
        # resend's time.
        record: dict[str, object] | None = getattr(self._call, "pending_retry", None)
        self._call.pending_retry = None
        while True:
            sent = [False]
            try:
                try:
                    return self._http_post_once(
                        payload,
                        timeout_seconds=timeout_seconds,
                        session_id=session_id,
                        sent=sent,
                    )
                finally:
                    if record is not None and sent[0]:
                        self._log_event("upstream.retry", record)
            except HttpUpstreamTimeout as timeout:
                if previous is None:
                    raise
                # The caller is told what the retry was for, not only that it ran out.
                raise _timeout_after(timeout, previous) from timeout
            except HttpUpstreamError as exc:
                if attempt >= health.http_retry_attempts:
                    raise
                # A request that never got a whole answer may still have arrived,
                # so only one that is safe to send twice is sent again.
                lost_and_safe = exc.connection_lost and self._safe_to_send_twice(payload)
                if not (lost_and_safe or _is_retryable_http_error(exc, retryable)):
                    raise
                attempt += 1
                previous = exc
                retry: dict[str, object] = {
                    "method": payload.get("method"),
                    "status": exc.status_code,
                    "attempt": attempt,
                    "attempts": health.http_retry_attempts,
                }
                if exc.connection_lost:
                    retry["reason"] = "connection_lost"
                if health.http_retry_backoff_seconds:
                    try:
                        backoff = self._step_timeout(health.http_retry_backoff_seconds)
                    except HttpUpstreamTimeout as timeout:
                        # The caller is told what the wait was for, not only that it ended.
                        raise _timeout_after(timeout, exc) from exc
                    _retry_wait(backoff)
                record = retry

    def _retryable_status_codes(self, payload: dict[str, Any]) -> frozenset[int]:
        if payload.get("method") != "tools/call":
            return RETRYABLE_HTTP_STATUS_CODES
        if self._safe_to_send_twice(payload):
            return STATELESS_TOOL_CALL_RETRYABLE_STATUS_CODES
        return TOOL_CALL_RETRYABLE_STATUS_CODES

    def _safe_to_send_twice(self, payload: dict[str, Any]) -> bool:
        if payload.get("method") != "tools/call":
            return True
        # Only the operator's word makes a call safe to send twice: the upstream is
        # not declared mutating and is tagged stateless.
        return not self.upstream.mutating and STATELESS_TAG in self.upstream.tags

    def _log_event(self, event: str, fields: dict[str, object]) -> None:
        if self._event_logger is None:
            return
        try:
            self._event_logger(event, self.upstream.name, fields)
        except Exception:
            # A log that cannot be written changes nothing about the call.
            pass

    def _http_post_once(
        self,
        payload: dict[str, Any],
        *,
        timeout_seconds: int,
        session_id: str | None = None,
        sent: list[bool] | None = None,
    ) -> "_HttpResponse":
        headers = self._headers(session_id)
        body = json.dumps(payload, sort_keys=True).encode()

        # The opener calls on_sent once the request is written; an injected
        # opener that never does leaves the send unmarked. A caller that keeps
        # no `sent` mark asks for no report, so the request carries none.
        on_sent: Callable[[], None] | None = None
        if sent is not None:
            marks = sent

            def mark_sent() -> None:
                marks[0] = True

            on_sent = mark_sent
        request = _OutgoingRequest(
            self.upstream.command, data=body, headers=headers, on_sent=on_sent
        )
        # Time left for this send; none left means it does not go out.
        step_timeout = self._step_timeout(timeout_seconds)
        try:
            with self._open_request(request, timeout=step_timeout) as response:
                response_body = self._read_body(response, timeout_seconds)
                return _HttpResponse(
                    status=response.status,
                    content_type=response.headers.get(CONTENT_TYPE_HEADER, ""),
                    body=response_body,
                    session_id=response.headers.get(MCP_SESSION_ID_HEADER) or None,
                )
        except urllib.error.HTTPError as exc:
            status_code = exc.code
            # The body is not read: nothing in it changes what is done next.
            exc.close()
            message = f"upstream HTTP request failed: {self.upstream.name}: status {status_code}"
            if status_code == 404 and session_id is not None:
                raise HttpSessionExpired(message, session_id) from exc
            raise HttpUpstreamError(message, status_code=status_code) from exc
        except IncompleteRead as exc:
            raise HttpUpstreamError(
                f"upstream response cut short: {self.upstream.name}",
                connection_lost=True,
            ) from exc
        except TimeoutError as exc:
            raise HttpUpstreamTimeout(f"upstream timed out: {self.upstream.name}") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise HttpUpstreamTimeout(f"upstream timed out: {self.upstream.name}") from exc
            # Refused, reset or broken while the request was sent: no answer came.
            # The log gets only the kind; a redirect's reason holds the upstream's
            # Location, which can echo a token.
            if isinstance(exc, _RedirectRefused):
                kind = "redirect refused"
            elif isinstance(exc.reason, OSError):
                kind = type(exc.reason).__name__
            else:
                kind = "request not sent"
            raise HttpUpstreamError(
                f"upstream HTTP request failed: {self.upstream.name}: {exc.reason}",
                connection_lost=isinstance(exc.reason, OSError),
                log_text=f"upstream HTTP request failed: {self.upstream.name}: {kind}",
            ) from exc
        except ValueError as exc:
            # http.client refuses a header value it cannot write as Latin-1,
            # before anything is sent. Its text can quote the value, a secret,
            # so only the kind is kept.
            failed = f"upstream HTTP request failed: {self.upstream.name}: {type(exc).__name__}"
            raise HttpUpstreamError(failed) from exc
        except (HTTPException, OSError) as exc:
            # Closed before the status line, or reset or broken in the body. urllib
            # wraps only what fails while the request is sent.
            raise HttpUpstreamError(
                f"upstream connection lost: {self.upstream.name}: {type(exc).__name__}",
                connection_lost=True,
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
                f"upstream returned error: {self.upstream.name}: {error.get('message')}",
                log_text=f"upstream returned error: {self.upstream.name}",
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise HttpUpstreamError(f"upstream response missing result: {self.upstream.name}")
        if response.get("id") != request_id:
            raise HttpUpstreamError(
                f"upstream response id mismatch: {self.upstream.name}: "
                f"expected {request_id}, received {_response_identity(response)}",
                log_text=f"upstream response id mismatch: {self.upstream.name}",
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
    loaded = _load_json(response.body, upstream_name)
    if not isinstance(loaded, dict):
        raise HttpUpstreamError(f"upstream response must be an object: {upstream_name}")
    return loaded


def _load_json(body: bytes | str, upstream_name: str) -> Any:
    """The decoded body; a sign-in page or other non-JSON answer is an upstream error."""
    try:
        text = body.decode() if isinstance(body, bytes) else body
        return json.loads(text)
    except ValueError as exc:
        raise HttpUpstreamError(f"upstream response is not JSON: {upstream_name}") from exc


def _parse_sse_response(body: bytes, upstream_name: str) -> dict[str, Any]:
    data_lines: list[str] = []
    try:
        text = body.decode()
    except ValueError as exc:
        raise HttpUpstreamError(f"upstream response is not JSON: {upstream_name}") from exc
    for line in text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line.removeprefix("data:").strip())
        if not line and data_lines:
            loaded = _load_json("\n".join(data_lines), upstream_name)
            if not isinstance(loaded, dict):
                raise HttpUpstreamError(f"upstream response must be an object: {upstream_name}")
            return loaded
    if data_lines:
        loaded = _load_json("\n".join(data_lines), upstream_name)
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
    return error.status_code in status_codes


def _timeout_after(timeout: HttpUpstreamTimeout, retried: HttpUpstreamError) -> HttpUpstreamTimeout:
    """A timeout that names the failure the retry was for."""
    if retried.connection_lost:
        cause = "a lost connection"
    else:
        cause = f"status {retried.status_code}"
    expired = HttpUpstreamTimeout(
        f"{timeout} after {cause}",
        status_code=retried.status_code,
        connection_lost=retried.connection_lost,
    )
    expired.after = cause
    return expired


def _retry_wait(backoff_seconds: float) -> None:
    threading.Event().wait(backoff_seconds)
