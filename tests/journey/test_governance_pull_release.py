"""A refused governance fetch does not keep its connection open."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
from urllib.error import HTTPError

import pytest

from mcp_broker.governance_pull import GovernancePullError, _fetch_localhost_url

pytestmark = pytest.mark.journey


class _Refusing(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(500)
        self.send_header("Content-Length", "7")
        self.end_headers()
        self.wfile.write(b"refused")

    def log_message(self, format: str, *args: object) -> None:
        return


def test_a_refused_fetch_closes_the_error_response(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Refusing)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        source_url = f"http://127.0.0.1:{server.server_port}/bundle.json"

        with pytest.raises(GovernancePullError, match="governance fetch failed") as raised:
            _fetch_localhost_url(source_url=source_url, state_dir=tmp_path)

        refusal = raised.value.__cause__
        assert isinstance(refusal, HTTPError)
        assert refusal.fp.closed
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
