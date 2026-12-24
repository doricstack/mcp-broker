"""The status file never goes back to an older request count."""

from __future__ import annotations

import json
from pathlib import Path
import threading

import pytest

from mcp_broker.daemon import BrokerDaemon

pytestmark = pytest.mark.unit


class SlowFirstLook(BrokerDaemon):
    """The real daemon, whose first look at its upstreams waits to be let go."""

    looking = threading.Event()
    go = threading.Event()

    def _upstream_health(
        self, *, restart_upstreams: set[str] | None = None
    ) -> dict[str, dict[str, object]]:
        if not self.looking.is_set():
            self.looking.set()
            assert self.go.wait(timeout=20)
        return super()._upstream_health(restart_upstreams=restart_upstreams)


def test_a_slow_snapshot_does_not_overwrite_a_newer_count(tmp_path: Path) -> None:
    daemon = SlowFirstLook(runtime_root=tmp_path, socket_path=tmp_path / "unused.sock")
    first = threading.Thread(target=daemon._write_request_log, args=("1", "first", {"result": {}}))
    first.start()
    try:
        assert daemon.looking.wait(timeout=20)
        daemon._write_request_log("2", "second", {"error": {}})
    finally:
        daemon.go.set()
        first.join(timeout=20)

    snapshot = json.loads(daemon.status_snapshot_path.read_text(encoding="utf-8"))
    assert snapshot["requests_total"] == 2
    assert snapshot["request_errors_total"] == 1
    assert snapshot["last_request_method"] == "second"
    assert snapshot["last_request_status"] == "error"
