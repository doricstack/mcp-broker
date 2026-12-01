"""What a daemon reports, and in what order, when it stops or evicts upstream clients."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import json
from pathlib import Path
import sys
import tempfile
import threading
import time

import pytest

from mcp_broker.config import (
    BrokerConfig,
    BrokerSettings,
    ResourcePolicy,
    RuntimeConfig,
    UpstreamConfig,
)
from mcp_broker.daemon import BrokerDaemon
from mcp_broker.upstream_stdio import StdioUpstreamProcess
from tests.support.gated_daemon import (
    block_record_removal,
    gated_daemon,
    let_go,
    record_of,
    started,
    wait_until_reached,
)
from tests.support.gated_mcp_server import HOLD_STOP, STOP

pytestmark = pytest.mark.journey

# Short enough that a test sees several sweeps while it waits.
QUICK_SWEEP_SECONDS = 0.05
LONG_AGO_SECONDS = 3600.0
# Each upstream's idle limit. The last is not a number, so comparing it fails.
IDLE_LIMITS: dict[str, object] = {"ps": 60, "ps0": 0, "ps1": 1, "odd": "soon"}


@pytest.fixture
def directory() -> Iterator[Path]:
    # A Unix socket path has a short length limit, so tmp_path is too deep.
    with tempfile.TemporaryDirectory(prefix="mb-retire-", dir="/tmp") as name:
        yield Path(name)


def _upstream(name: str, mode: str, idle_limit: object) -> UpstreamConfig:
    return UpstreamConfig(
        name=name,
        command=sys.executable,
        mode=mode,
        tool_prefix=name,
        resources=ResourcePolicy(idle_timeout_seconds=idle_limit),  # type: ignore[arg-type]
    )


def _daemon(directory: Path) -> BrokerDaemon:
    upstreams = {name: _upstream(name, "per_session", limit) for name, limit in IDLE_LIMITS.items()}
    upstreams["shared"] = _upstream("shared", "shared", 60)
    runtime = RuntimeConfig(
        root=directory / "runtime",
        socket_path=directory / "broker.sock",
        log_dir=directory / "runtime" / "logs",
        state_dir=directory / "runtime" / "state",
        secrets_dir=directory / "runtime" / "secrets",
    )
    config = BrokerConfig(
        runtime=runtime, broker=BrokerSettings(), profiles={}, upstreams=upstreams
    )
    return BrokerDaemon(
        runtime_root=runtime.root, socket_path=runtime.socket_path, broker_config=config
    )


def _session_client(daemon: BrokerDaemon, name: str, session: str) -> StdioUpstreamProcess:
    client = daemon._stdio_client(name, session_id=session)
    assert isinstance(client, StdioUpstreamProcess)
    return client


def _idle_session_client(daemon: BrokerDaemon, name: str, session: str) -> StdioUpstreamProcess:
    """A session's client that was last used an hour ago."""
    client = _session_client(daemon, name, session)
    client.record_activity(monotonic_seconds=time.monotonic() - LONG_AGO_SECONDS)
    return client


def _events(daemon: BrokerDaemon, name: str) -> list[dict[str, object]]:
    if not daemon.log_path.exists():
        return []
    lines = daemon.log_path.read_text(encoding="utf-8").splitlines()
    return [entry for entry in map(json.loads, lines) if entry["event"] == name]


def _reaped(daemon: BrokerDaemon, event: str) -> list[tuple[object, object]]:
    """Who each logged eviction names, and what it says was left running."""
    return [
        (entry.get("upstream"), entry.get("remaining_broker_processes"))
        for entry in _events(daemon, event)
    ]


def _until(condition: Callable[[], bool], *, seconds: float = 10.0) -> bool:
    """Whether the condition came true before the time ran out."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def _answering_sessions(daemon: BrokerDaemon, *sessions: str) -> list[StdioUpstreamProcess]:
    """Running clients whose servers have replied, so each is ready for a stop."""
    clients = [_session_client(daemon, "ps", session) for session in sessions]
    for client in clients:
        client.list_tools(timeout_seconds=5)
    return clients


def test_each_close_runs_on_a_thread_named_for_it(directory: Path) -> None:
    daemon = gated_daemon(directory, HOLD_STOP)
    _answering_sessions(daemon, "a", "b", "c")
    stopper, reports = started(daemon._shutdown_upstreams)
    try:
        wait_until_reached(directory, STOP, servers=3)
        closing = [thread.name for thread in threading.enumerate() if thread is not stopper]
    finally:
        let_go(directory, STOP)
    stopper.join(timeout=10)

    assert closing.count("mcp-broker-close") == 3
    assert reports == [
        {"stopped_upstreams": ["ps:a", "ps:b", "ps:c"], "remaining_broker_processes": []}
    ]


def test_a_failed_stop_is_logged_with_what_went_wrong(directory: Path) -> None:
    daemon = gated_daemon(directory)
    _answering_sessions(daemon, "a", "b")
    block_record_removal(daemon, ("ps", "b"))

    with pytest.raises(OSError) as raised:
        daemon._shutdown_upstreams()

    assert str(record_of(daemon, ("ps", "b"))) in str(raised.value)
    errors = _events(daemon, "upstream.stop_error")
    assert [(error["upstream"], error.get("error")) for error in errors] == [
        ("ps:b", str(raised.value))
    ]


def test_a_shutdown_stops_shared_and_session_clients_in_name_order(directory: Path) -> None:
    daemon = _daemon(directory)
    daemon._stdio_client("shared", session_id=None)
    _session_client(daemon, "ps", "b")
    _session_client(daemon, "ps", "a")

    report = daemon._shutdown_upstreams()

    assert report["stopped_upstreams"] == ["ps:a", "ps:b", "shared"]


def test_a_session_end_stops_its_clients_in_upstream_name_order(directory: Path) -> None:
    daemon = _daemon(directory)
    for name in ("ps1", "ps", "ps0"):
        _session_client(daemon, name, "s")
    _session_client(daemon, "ps", "other")

    report = daemon._shutdown_session_upstreams("s")

    assert report["stopped_upstreams"] == ["ps:s", "ps0:s", "ps1:s"]
    assert list(daemon._stdio_upstreams) == [("ps", "other")]


def _running_shared(daemon: BrokerDaemon) -> str:
    daemon._stdio_client("shared", session_id=None)
    return "shared"


def _session_without_a_limit(daemon: BrokerDaemon) -> tuple[str, str]:
    _idle_session_client(daemon, "ps0", "s")
    return ("ps0", "s")


def _session_just_used(daemon: BrokerDaemon) -> tuple[str, str]:
    _session_client(daemon, "ps", "busy")
    return ("ps", "busy")


@pytest.mark.parametrize(
    "left_alone", [_running_shared, _session_without_a_limit, _session_just_used]
)
def test_a_client_the_sweep_leaves_alone_does_not_hide_the_idle_one_after_it(
    directory: Path,
    left_alone: Callable[[BrokerDaemon], str | tuple[str, str]],
) -> None:
    daemon = _daemon(directory)
    kept = left_alone(daemon)
    idle = _idle_session_client(daemon, "ps", "idle")

    reaped = daemon._reap_idle_upstreams()

    assert [(key, client) for key, client, _remaining in reaped] == [(("ps", "idle"), idle)]
    assert list(daemon._stdio_upstreams) == [kept]


def test_an_idle_limit_of_one_second_is_still_a_limit(directory: Path) -> None:
    daemon = _daemon(directory)
    _idle_session_client(daemon, "ps1", "s")

    reaped = daemon._reap_idle_upstreams()

    assert [key for key, _client, _remaining in reaped] == [("ps1", "s")]
    assert daemon._stdio_upstreams == {}


def test_a_reaped_idle_client_is_logged_by_name(directory: Path) -> None:
    daemon = _daemon(directory)
    _idle_session_client(daemon, "ps", "s1")

    daemon._reap_idle_upstreams()

    assert _reaped(daemon, "upstream.reaped_idle") == [("ps:s1", [])]
    assert _reaped(daemon, "upstream.reaped_exited") == []


def test_a_reaped_exited_client_is_logged_as_exited(directory: Path) -> None:
    daemon = _daemon(directory)
    client = daemon._stdio_client("shared", session_id=None)
    assert isinstance(client, StdioUpstreamProcess)
    client.ensure_running()
    process = client._process
    assert process is not None
    process.kill()
    process.wait(timeout=5)

    daemon._reap_idle_upstreams()

    assert _reaped(daemon, "upstream.reaped_exited") == [("shared", [])]
    assert _reaped(daemon, "upstream.reaped_idle") == []


def test_a_started_daemon_sweeps_idle_clients_on_its_interval(directory: Path) -> None:
    daemon = _daemon(directory)
    daemon.janitor_sweep_interval_seconds = QUICK_SWEEP_SECONDS
    _idle_session_client(daemon, "ps", "s1")

    daemon.start()
    try:
        swept = _until(lambda: ("ps", "s1") not in daemon._stdio_upstreams)
    finally:
        daemon.stop()

    assert swept, "the janitor never swept the idle client"
    assert [entry["upstream"] for entry in _events(daemon, "upstream.reaped_idle")] == ["ps:s1"]


def test_a_sweep_that_fails_is_logged_and_the_janitor_sweeps_again(directory: Path) -> None:
    daemon = _daemon(directory)
    daemon.janitor_sweep_interval_seconds = QUICK_SWEEP_SECONDS
    # Its idle limit is not a number, so every sweep that reaches it fails.
    _session_client(daemon, "odd", "s")
    with pytest.raises(TypeError) as refused:
        daemon._reap_idle_upstreams()

    daemon.start()
    try:
        logged_twice = _until(lambda: len(_events(daemon, "upstream.reap_error")) >= 2)
    finally:
        daemon.stop()

    assert logged_twice, "the janitor did not log two failed sweeps"
    failures = _events(daemon, "upstream.reap_error")
    assert {entry.get("error") for entry in failures} == {str(refused.value)}
