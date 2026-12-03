"""The opener every HTTP upstream request goes through, built and used directly.

The module builds its own opener once, when it is imported, so these tests
build one the same way and pin what each part of it does over plain HTTP: the
redirect refusal, the report that a request was written, and the connection
that makes that report while writing a body the way http.client asked.
"""

from __future__ import annotations

import json
import socket
import threading
import urllib.error
import urllib.request

import pytest

from mcp_broker import upstream_http
from tests.unit.test_upstream_http_contract_part01 import FakeMcpHttpServer

pytestmark = pytest.mark.unit

_BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def _request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, data=_BODY, headers=_HEADERS, method="POST")


def test_the_opener_refuses_a_redirect_over_plain_http() -> None:
    with FakeMcpHttpServer() as target, FakeMcpHttpServer(redirect_to="") as origin:
        origin.redirect_to = target.url
        with pytest.raises(urllib.error.URLError) as caught:
            upstream_http._build_opener().open(_request(origin.url), timeout=5)

        assert target.records == [], "no request may reach the redirect target"
    assert type(caught.value) is upstream_http._RedirectRefused
    assert caught.value.reason == (
        f"upstream redirected to {target.url}; the configured URL must be the endpoint"
    )


def test_the_opener_reports_a_plain_http_request_once_it_is_written() -> None:
    reports: list[str] = []
    with FakeMcpHttpServer() as server:
        request = upstream_http._OutgoingRequest(
            server.url, data=_BODY, headers=_HEADERS, on_sent=lambda: reports.append("sent")
        )
        with upstream_http._build_opener().open(request, timeout=5) as response:
            status = response.status

        assert [record["method"] for record in server.records] == ["initialize"]
    assert status == 200
    assert reports == ["sent"]


def test_the_opener_sends_a_request_that_asks_for_no_report() -> None:
    with FakeMcpHttpServer() as server:
        with upstream_http._build_opener().open(_request(server.url), timeout=5) as response:
            status = response.status
            answer = json.loads(response.read())

        assert [record["method"] for record in server.records] == ["initialize"]
    assert status == 200
    assert answer["id"] == 1


def _take_one_chunked_request(listener: socket.socket, received: bytearray) -> None:
    connection, _ = listener.accept()
    with connection:
        connection.settimeout(5)
        try:
            while not received.endswith(b"0\r\n\r\n"):
                piece = connection.recv(4096)
                if not piece:
                    return
                received.extend(piece)
        except TimeoutError:
            return
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")


def test_a_body_http_client_chunks_is_written_in_chunks_and_reported() -> None:
    # http.client chunks a body it cannot size and tells endheaders so; the
    # connection has to pass that on, or the chunked header heads a raw body.
    received = bytearray()
    reports: list[str] = []
    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = threading.Thread(
            target=_take_one_chunked_request, args=(listener, received), daemon=True
        )
        server.start()
        connection = upstream_http._SendMarkingHTTPConnection(
            "127.0.0.1",
            listener.getsockname()[1],
            timeout=5,
            on_sent=lambda: reports.append("sent"),
        )
        try:
            connection.request("POST", "/mcp", body=iter([b"ab", b"cde"]))
            status = connection.getresponse().status
        finally:
            connection.close()
        server.join(timeout=5)

    head, _, body = bytes(received).partition(b"\r\n\r\n")
    assert b"Transfer-Encoding: chunked" in head
    assert body == b"2\r\nab\r\n3\r\ncde\r\n0\r\n\r\n"
    assert status == 200
    assert reports == ["sent"]
