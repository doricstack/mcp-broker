"""Daemon health, read while real upstream processes die, sign in and sit idle."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
from typing import cast

import pytest

from mcp_broker.config import BrokerConfig, BrokerSettings, RuntimeConfig, UpstreamConfig
from mcp_broker.daemon import BrokerDaemon
from mcp_broker.schema import AuthRepairPolicy
from mcp_broker.upstream_stdio import StdioUpstreamProcess
from tests.support import expiring_session_mcp_server, sample_mcp_server
from tests.support.gated_daemon import started

pytestmark = pytest.mark.journey

# What every log record carries besides the event itself.
RECORD_ENVELOPE = ("level", "pid", "ts")
REPAIR_FIELDS = (
    "auth_state",
    "auth_repair_attempts",
    "auth_repair_successes",
    "auth_repair_failures",
)


@pytest.fixture
def directory() -> Iterator[Path]:
    # A Unix socket path has a short length limit, so tmp_path is too deep.
    with tempfile.TemporaryDirectory(prefix="mb-health-", dir="/tmp") as name:
        yield Path(name)


def _sample_upstream(name: str, mode: str, working_dir: Path | None = None) -> UpstreamConfig:
    return UpstreamConfig(
        name=name,
        command=sys.executable,
        args=[sample_mcp_server.__file__],
        mode=mode,
        tool_prefix=name,
        working_dir=working_dir,
    )


def _daemon(directory: Path, *upstreams: UpstreamConfig) -> BrokerDaemon:
    root = directory / "runtime"
    config = BrokerConfig(
        runtime=RuntimeConfig(
            root, directory / "broker.sock", root / "logs", root / "state", root / "secrets"
        ),
        broker=BrokerSettings(),
        profiles={},
        upstreams={upstream.name: upstream for upstream in upstreams},
    )
    return BrokerDaemon(
        runtime_root=root, socket_path=config.runtime.socket_path, broker_config=config
    )


def _events(daemon: BrokerDaemon) -> list[dict[str, object]]:
    records = [json.loads(line) for line in daemon.log_path.read_text().splitlines()]
    return [
        {key: value for key, value in record.items() if key not in RECORD_ENVELOPE}
        for record in records
    ]


def _wait_until(holds: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not holds():
        if time.monotonic() >= deadline:
            pytest.fail(f"never happened: {what}")
        time.sleep(0.01)


def _idle_health(**extra: object) -> dict[str, object]:
    return {
        "state": "configured",
        "pid": None,
        "cpu_percent": None,
        "memory_mb": None,
        "restarts": 0,
        "last_error": None,
    } | extra


def test_a_restart_that_fails_during_a_health_read_is_logged_with_its_error(
    directory: Path,
) -> None:
    working_dir = directory / "upstream-cwd"
    working_dir.mkdir()
    daemon = _daemon(directory, _sample_upstream("store", "shared", working_dir))
    try:
        daemon._list_stdio_upstream("store", 10)
        client = cast(StdioUpstreamProcess, daemon._stdio_upstreams["store"])
        leader = client.pid
        assert leader is not None
        os.killpg(leader, signal.SIGKILL)
        _wait_until(lambda: client.status == "exited", "the killed upstream exiting")
        # With its working directory gone, the upstream cannot start again.
        working_dir.rmdir()

        health = daemon._upstream_health()["store"]
    finally:
        daemon._shutdown_upstreams()

    error = str(health["last_error"])
    # The operating system's own words follow, naming the directory it missed.
    assert error.startswith("upstream failed to start: store: ")
    assert str(working_dir) in error
    assert health == _idle_health(state="backoff", last_error=error, auth_probe="none")
    assert _events(daemon)[-2:] == [
        # The client's own report of the failed start, then the health read's.
        {"event": "upstream.backoff", "state": "backoff", "upstream": "store"},
        {"event": "upstream.backoff", "state": "backoff", "upstream": "store", "error": error},
    ]


def test_a_session_upstream_is_not_reported_through_another_upstreams_sessions(
    directory: Path,
) -> None:
    daemon = _daemon(
        directory,
        _sample_upstream("alpha", "per_session"),
        _sample_upstream("beta", "per_session"),
    )
    try:
        daemon._list_stdio_upstream("alpha", 10, session_id="s1")

        health = daemon._upstream_health()
    finally:
        daemon._shutdown_upstreams()

    assert health["alpha"] == _idle_health(state="running", sessions=1, auth_probe="none")
    assert health["beta"] == _idle_health(auth_probe="none")


def test_health_reports_an_upstream_unauthenticated_while_its_auth_repair_runs(
    directory: Path,
) -> None:
    server = expiring_session_mcp_server
    upstream = UpstreamConfig(
        name="notes",
        command=sys.executable,
        args=[server.__file__, str(directory)],
        mode="shared",
        tool_prefix="notes",
        auth_repair=AuthRepairPolicy(
            tool=server.SIGN_IN_TOOL, trigger_errors=(server.EXPIRED_TEXT,), timeout_seconds=20
        ),
    )
    daemon = _daemon(directory, upstream)
    before = daemon._upstream_health()["notes"]
    caller, outcome = started(lambda: daemon._call_stdio_upstream("notes", "list_notes", {}, 20))
    try:
        # A call that ended already will never reach the sign-in, so stop waiting.
        _wait_until(
            lambda: server.reached(directory).exists() or not caller.is_alive(),
            "the upstream starting its sign-in",
        )
        assert server.reached(directory).exists(), f"the call ended early: {outcome}"
        during = daemon._upstream_health()["notes"]
        server.release(directory).touch()
        caller.join(timeout=20)
        after = daemon._upstream_health()["notes"]
    finally:
        server.release(directory).touch()
        caller.join(timeout=20)
        daemon._shutdown_upstreams()

    assert outcome == [{"content": [{"type": "text", "text": server.ANSWER_TEXT}]}]
    # No repair has been tried yet, so health carries no repair history at all.
    assert before == _idle_health(auth_probe="auth_repair_configured")
    assert {name: during[name] for name in REPAIR_FIELDS} == {
        "auth_state": "unauthenticated",
        "auth_repair_attempts": 1,
        "auth_repair_successes": 0,
        "auth_repair_failures": 0,
    }
    assert {name: after[name] for name in REPAIR_FIELDS} == {
        "auth_state": "authenticated",
        "auth_repair_attempts": 1,
        "auth_repair_successes": 1,
        "auth_repair_failures": 0,
    }
