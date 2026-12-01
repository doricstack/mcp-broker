"""A daemon stops its upstreams together, and ends what a dead daemon left running."""

from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading

import pytest

from mcp_broker.daemon import BrokerDaemon
from mcp_broker.runtime_reaper import ReapReport, RuntimePaths, RuntimeReaper, format_report
from mcp_broker.upstream_stdio import StdioUpstreamProcess
from tests.journey.test_daemon_resource_release import _request
from tests.journey.test_idle_janitor_contract import _config
from tests.journey.test_reaper_ownership import (
    ABANDONING_BROKER,
    LEADER,
    SOURCE_ROOT,
    _is_gone,
    _until,
)
from tests.support import signal_guard
from tests.support.gated_daemon import (
    block_record_removal,
    gated_daemon,
    let_go,
    record_of,
    started,
    wait_until_reached,
)
from tests.support.gated_mcp_server import HOLD_STOP, STOP
from tests.support.refused_resources import no_new_threads

pytestmark = pytest.mark.journey


@pytest.fixture
def directory() -> Iterator[Path]:
    # A Unix socket path has a short length limit, so tmp_path is too deep.
    with tempfile.TemporaryDirectory(prefix="mb-stop-", dir="/tmp") as name:
        yield Path(name)


def _daemon(directory: Path) -> BrokerDaemon:
    config = _config(directory)
    return BrokerDaemon(
        runtime_root=directory / "runtime",
        socket_path=directory / "broker.sock",
        broker_config=config,
    )


def _answering_sessions(daemon: BrokerDaemon, *sessions: str) -> list[StdioUpstreamProcess]:
    """Running clients whose servers have replied, so each is ready for a stop."""
    clients = []
    for session in sessions:
        client = daemon._stdio_client("ps", session_id=session)
        assert isinstance(client, StdioUpstreamProcess)
        client.list_tools(timeout_seconds=5)
        clients.append(client)
    return clients


def _events(daemon: BrokerDaemon, name: str) -> list[dict[str, object]]:
    lines = daemon.log_path.read_text(encoding="utf-8").splitlines()
    return [entry for entry in map(json.loads, lines) if entry["event"] == name]


def _stale_socket_record(paths: RuntimePaths, socket_name: str) -> None:
    record = {"owner": "mcp-broker", "socket_name": socket_name, "pid": 1, "boot_id": "gone"}
    (paths.socket_owner_dir / f"z-{socket_name}.json").write_text(
        json.dumps(record), encoding="utf-8"
    )


def test_a_shutdown_closes_every_upstream_at_the_same_time(directory: Path) -> None:
    daemon = gated_daemon(directory, HOLD_STOP)
    clients = _answering_sessions(daemon, "a", "b", "c")
    processes = [client._process for client in clients]
    stopper, reports = started(daemon._shutdown_upstreams)
    try:
        wait_until_reached(directory, STOP, servers=3)
        # One close after another would have ended the first to reach the last.
        assert [process.poll() for process in processes if process] == [None, None, None]
    finally:
        let_go(directory, STOP)
    stopper.join(timeout=10)

    assert reports == [
        {"stopped_upstreams": ["ps:a", "ps:b", "ps:c"], "remaining_broker_processes": []}
    ]


def test_a_shutdown_reports_every_failure_and_raises_the_first_by_name(directory: Path) -> None:
    daemon = gated_daemon(directory)
    _answering_sessions(daemon, "a", "b", "c")
    for session in ("a", "c"):
        block_record_removal(daemon, ("ps", session))

    with pytest.raises(OSError) as raised:
        daemon._shutdown_upstreams()

    assert str(record_of(daemon, ("ps", "a"))) in str(raised.value)
    errors = _events(daemon, "upstream.stop_error")
    assert [error["upstream"] for error in errors] == ["ps:a", "ps:c"]


def test_a_close_that_is_interrupted_is_not_reported_as_stopped(directory: Path) -> None:
    daemon = _daemon(directory)
    assert daemon.broker_config is not None

    def interrupt_the_stop(event: str, _name: str, _fields: dict[str, object]) -> None:
        if event == "upstream.stop":
            raise KeyboardInterrupt

    client = StdioUpstreamProcess(
        daemon.broker_config.upstreams["ps"],
        runtime_state_dir=directory / "rs",
        event_logger=interrupt_the_stop,
    )
    client.ensure_running()
    daemon._stdio_upstreams[("ps", "a")] = client

    with pytest.raises(KeyboardInterrupt):
        daemon._shutdown_upstreams()


def test_a_shutdown_without_threads_still_closes_every_upstream(directory: Path) -> None:
    daemon = _daemon(directory)
    clients = [daemon._stdio_client("ps", session_id=session) for session in ("a", "b")]

    with no_new_threads():
        report = daemon._shutdown_upstreams()

    assert report["stopped_upstreams"] == ["ps:a", "ps:b"]
    for client in clients:
        with pytest.raises(Exception, match="shut down"):
            client.ensure_running()


def test_a_daemon_start_ends_what_a_dead_daemon_left_running(directory: Path) -> None:
    root = directory / "runtime"
    pids_file = directory / "members.json"
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            ABANDONING_BROKER,
            str(root),
            json.dumps(["kept"]),
            str(pids_file),
            LEADER,
        ],
        env={**os.environ, "PYTHONPATH": signal_guard.child_pythonpath(SOURCE_ROOT)},
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )
    members: list[int] = []
    daemon = _daemon(directory)
    try:
        assert done.returncode == 0, done.stderr
        members = json.loads(pids_file.read_text(encoding="utf-8"))
        record = RuntimePaths.from_root(root).upstream_pid_dir / "abandoned.json"
        assert record.is_file()

        daemon.start()

        assert _until(lambda: all(_is_gone(pid) for pid in members))
        assert not record.exists()
        assert _events(daemon, "daemon.reaped")[0]["killed_orphans"] == ["abandoned"]
    finally:
        daemon.stop()
        for pid in members:
            if not _is_gone(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("torn", [b"{", b'{"owner": "\xff"}'])
def test_a_record_that_cannot_be_read_does_not_hide_the_ones_after_it(
    directory: Path, torn: bytes
) -> None:
    paths = RuntimePaths.from_root(directory / "runtime")
    paths.ensure()
    for record_directory in (paths.upstream_pid_dir, paths.socket_owner_dir):
        (record_directory / "a-torn.json").write_bytes(torn)
        (record_directory / "b-folder.json").mkdir()
    _stale_socket_record(paths, "z.sock")

    report = RuntimeReaper(paths).reap()

    assert report.stale_sockets == ("z.sock",)
    assert report.unreadable_records == ("a-torn.json", "b-folder.json") * 2
    assert (paths.upstream_pid_dir / "a-torn.json").read_bytes() == torn
    assert format_report(report)[-1] == (
        "left in place, cannot be read: "
        "a-torn.json, b-folder.json, a-torn.json, b-folder.json"
    )


def test_a_record_that_goes_away_before_it_is_read_is_not_reported(directory: Path) -> None:
    paths = RuntimePaths.from_root(directory / "runtime")
    paths.ensure()
    _stale_socket_record(paths, "gone.sock")

    def read_after_removal(metadata_path: Path) -> dict[str, object]:
        metadata_path.unlink()
        return json.loads(metadata_path.read_bytes())

    assert RuntimeReaper(paths, read_metadata=read_after_removal).reap() == ReapReport()


def test_a_daemon_start_reports_a_record_it_cannot_read(directory: Path) -> None:
    daemon = _daemon(directory)
    daemon._paths.ensure()
    (daemon._paths.upstream_pid_dir / "torn.json").write_bytes(b"{")

    daemon.start()
    try:
        assert _events(daemon, "daemon.reaped")[0]["unreadable_records"] == ["torn.json"]
    finally:
        daemon.stop()


def test_a_reap_that_fails_does_not_stop_the_start(directory: Path) -> None:
    daemon = _daemon(directory)
    daemon._paths.ensure()
    # A directory where the stale socket should be cannot be unlinked.
    _stale_socket_record(daemon._paths, "stuck.sock")
    (daemon._paths.sockets_dir / "stuck.sock").mkdir()

    daemon.start()
    try:
        assert len(_events(daemon, "daemon.reap_error")) == 1
        assert "result" in _request(daemon.socket_path, "broker/health")
    finally:
        daemon.stop()


def test_a_start_with_nothing_to_reap_says_nothing(directory: Path) -> None:
    daemon = _daemon(directory)

    daemon.start()
    try:
        assert _events(daemon, "daemon.reaped") == []
        assert _events(daemon, "daemon.reap_error") == []
    finally:
        daemon.stop()
