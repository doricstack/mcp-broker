"""A daemon step that fails leaves no socket, process or lock held behind it."""

from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import cast

import pytest

import mcp_broker
from mcp_broker.config import BrokerConfig, BrokerSettings, RuntimeConfig, UpstreamConfig
from mcp_broker.daemon import BrokerDaemon
from mcp_broker.runtime_reaper import RuntimePaths
from mcp_broker.upstream_stdio import StdioUpstreamProcess
from tests.support import signal_guard
from tests.support.refused_resources import (
    no_new_thread_named,
    no_new_threads,
    no_room_in_files,
)

pytestmark = pytest.mark.journey

# An upstream that stays up until its input closes or it is signalled.
WAITING_UPSTREAM = "import sys; sys.stdin.read()"


@pytest.fixture
def directory() -> Iterator[Path]:
    # A Unix socket path has a short length limit, so tmp_path is too deep.
    with tempfile.TemporaryDirectory(prefix="mb-release-", dir="/tmp") as name:
        yield Path(name)


def _daemon(directory: Path, config: BrokerConfig | None = None) -> BrokerDaemon:
    return BrokerDaemon(
        runtime_root=directory / "runtime",
        socket_path=directory / "broker.sock",
        broker_config=config,
    )


def _config(
    directory: Path,
    *,
    mode: str = "shared",
    upstreams: tuple[str, ...] = (),
    settings: BrokerSettings | None = None,
) -> BrokerConfig:
    root = directory / "runtime"
    return BrokerConfig(
        runtime=RuntimeConfig(
            root, directory / "broker.sock", root / "logs", root / "state", root / "secrets"
        ),
        broker=settings or BrokerSettings(),
        profiles={},
        upstreams={
            name: UpstreamConfig(
                name=name,
                command=sys.executable,
                args=["-c", WAITING_UPSTREAM],
                mode=mode,
                tool_prefix=name,
            )
            for name in upstreams
        },
    )


def _running_client(
    daemon: BrokerDaemon, name: str, session_id: str | None = None
) -> StdioUpstreamProcess:
    client = cast(StdioUpstreamProcess, daemon._stdio_client(name, session_id=session_id))
    client.ensure_running()
    return client


def _make_stop_fail(client: StdioUpstreamProcess) -> Path:
    """Put a directory where the process record belongs, so removing it fails."""
    record = client._process_metadata_path
    assert record is not None
    record.unlink()
    record.mkdir()
    return record


def _owner_file(daemon: BrokerDaemon) -> Path:
    paths = RuntimePaths.from_root(daemon.runtime_root)
    return paths.socket_owner_dir / f"{daemon.socket_path.name}.json"


def _listen_without_threads(daemon: BrokerDaemon) -> None:
    daemon._paths.ensure()
    daemon._acquire_lock()
    daemon._listen_and_announce()


def _request(socket_path: Path, method: str) -> dict[str, object]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(socket_path))
        client.sendall(json.dumps({"id": 1, "method": method}).encode("utf-8") + b"\n")
        return json.loads(client.makefile("rb").readline())


def _logged_events(daemon: BrokerDaemon) -> list[str]:
    return [json.loads(line)["event"] for line in daemon.log_path.read_text().splitlines()]


def _assert_released(daemon: BrokerDaemon) -> None:
    assert not daemon.socket_path.exists()
    assert not _owner_file(daemon).is_file()
    successor = BrokerDaemon(runtime_root=daemon.runtime_root, socket_path=daemon.socket_path)
    successor.start()
    successor.stop()


def test_a_connection_whose_thread_cannot_start_is_closed_and_serving_goes_on(
    directory: Path,
) -> None:
    daemon = _daemon(directory)
    daemon.start()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            with no_new_threads():
                client.connect(str(daemon.socket_path))
                assert client.recv(1) == b""

        assert "result" in _request(daemon.socket_path, "broker/health")
        assert "connection.rejected" in _logged_events(daemon)
    finally:
        daemon.stop()


def test_a_connection_that_cannot_be_configured_is_closed(directory: Path) -> None:
    # No socket accepts a timeout this large, so settimeout() raises.
    settings = BrokerSettings(socket_read_timeout_seconds=10**20)
    daemon = _daemon(directory, _config(directory, settings=settings))
    ours, theirs = socket.socketpair()
    with ours, theirs:
        with pytest.raises(OverflowError):
            daemon._handle_connection_with_context(ours)

        assert ours.fileno() == -1


def test_a_stop_that_cannot_stop_an_upstream_still_releases_the_daemon(directory: Path) -> None:
    daemon = _daemon(directory, _config(directory, upstreams=("alpha", "beta")))
    daemon.start()
    alpha = _running_client(daemon, "alpha")
    beta = _running_client(daemon, "beta")
    record = _make_stop_fail(alpha)
    try:
        daemon.stop()

        assert beta.status == "configured"
        assert "daemon.cleanup_error" in _logged_events(daemon)
        assert json.loads(daemon.status_snapshot_path.read_text())["status"] == "stopped"
        record.rmdir()
        _assert_released(daemon)
    finally:
        alpha.stop()
        beta.stop()


def test_a_session_stop_goes_on_past_an_upstream_that_fails(directory: Path) -> None:
    config = _config(directory, mode="per_session", upstreams=("alpha", "beta"))
    daemon = _daemon(directory, config)
    alpha = _running_client(daemon, "alpha", "session")
    beta = _running_client(daemon, "beta", "session")
    record = _make_stop_fail(alpha)
    try:
        with pytest.raises(OSError) as raised:
            daemon._shutdown_session_upstreams("session")

        assert str(record) in str(raised.value)
        assert beta.status == "configured"
    finally:
        record.rmdir()
        alpha.stop()
        beta.stop()


def test_stopping_one_session_leaves_another_sessions_process_record(directory: Path) -> None:
    """A record the reaper cannot find is a process nothing will ever clean up."""
    daemon = _daemon(directory, _config(directory, mode="per_session", upstreams=("alpha",)))
    first = _running_client(daemon, "alpha", "first")
    # A client names its own session, so the name must never become a path.
    second = _running_client(daemon, "alpha", "../../second")
    records = RuntimePaths.from_root(daemon.runtime_root).upstream_pid_dir
    try:
        first.stop()

        left = [json.loads(path.read_text(encoding="utf-8")) for path in records.glob("*.json")]
        assert [record["pid"] for record in left] == [second.pid]
    finally:
        first.stop()
        second.stop()


def test_a_sweep_goes_on_past_an_upstream_that_fails_to_stop(directory: Path) -> None:
    config = _config(directory, mode="per_session", upstreams=("alpha", "beta"))
    daemon = _daemon(directory, config)
    alpha = _running_client(daemon, "alpha", "session")
    beta = _running_client(daemon, "beta", "session")
    record = _make_stop_fail(alpha)
    try:
        reaped = daemon._reap_idle_upstreams(now=time.monotonic() + 1_000_000)

        assert [client for _, client, _ in reaped] == [beta]
        assert beta.status == "configured"
        errors = [
            json.loads(line)
            for line in daemon.log_path.read_text().splitlines()
            if json.loads(line)["event"] == "upstream.reap_error"
        ]
        assert [error["upstream"] for error in errors] == ["alpha:session"]
        assert str(record) in errors[0]["error"]
    finally:
        record.rmdir()
        alpha.stop()
        beta.stop()


def test_a_join_that_raises_still_releases_the_daemon(directory: Path) -> None:
    daemon = _daemon(directory)
    _listen_without_threads(daemon)
    finish = threading.Event()
    janitor = threading.Thread(target=finish.wait)
    janitor.start()
    daemon._janitor_thread = janitor
    try:
        # No platform can wait this long, so the first thread join raises.
        with pytest.raises(OverflowError):
            daemon.join(timeout=float("inf"))
    finally:
        finish.set()
        janitor.join(timeout=5)

    _assert_released(daemon)


def test_a_cleanup_that_cannot_remove_a_file_still_releases_the_lock(directory: Path) -> None:
    daemon = _daemon(directory)
    _listen_without_threads(daemon)
    record = _owner_file(daemon)
    record.unlink()
    record.mkdir()

    with pytest.raises(OSError) as raised:
        daemon.stop()

    assert str(record) in str(raised.value)
    assert json.loads(daemon.status_snapshot_path.read_text())["status"] == "stopped"
    record.rmdir()
    _assert_released(daemon)


def test_a_serve_loop_that_loses_its_socket_asks_the_daemon_to_stop(directory: Path) -> None:
    daemon = _daemon(directory)
    daemon._paths.ensure()
    daemon._acquire_lock()
    # accept() on a socket that never listened fails at once.
    daemon._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

    daemon._serve_loop()

    assert daemon._stop_requested.is_set()
    _assert_released(daemon)


def test_a_serve_loop_that_cannot_join_its_threads_still_releases_the_daemon(
    directory: Path,
) -> None:
    daemon = _daemon(directory)
    daemon._paths.ensure()
    daemon._acquire_lock()
    daemon._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # A thread cannot join itself, so waiting for the connection threads raises.
    daemon._connection_threads = [threading.current_thread()]

    with pytest.raises(RuntimeError, match="cannot join current thread"):
        daemon._serve_loop()

    daemon._connection_threads = []
    _assert_released(daemon)


def test_a_serve_loop_that_raises_still_releases_the_daemon(directory: Path) -> None:
    daemon = _daemon(directory)
    _listen_without_threads(daemon)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(daemon.socket_path))
        daemon.log_path.unlink()
        daemon.log_path.mkdir()

        # The connection is rejected, and recording that fails too.
        with no_new_threads(), pytest.raises(OSError):
            daemon._serve_loop()

        assert client.recv(1) == b""

    assert daemon._stop_requested.is_set()
    daemon.log_path.rmdir()
    _assert_released(daemon)


@pytest.mark.parametrize("failing", ["mcp-broker-janitor", "mcp-broker-daemon"])
def test_a_thread_that_cannot_start_fails_the_start_cleanly(
    directory: Path, failing: str
) -> None:
    daemon = _daemon(directory)
    running_before = set(threading.enumerate())
    open_before = set(os.listdir("/dev/fd"))
    try:
        with no_new_thread_named(failing):
            with pytest.raises(RuntimeError, match="can't start new thread"):
                daemon.start()

        assert set(threading.enumerate()) == running_before
        assert set(os.listdir("/dev/fd")) == open_before
        assert json.loads(daemon.status_snapshot_path.read_text())["status"] == "stopped"
        _assert_released(daemon)
    finally:
        daemon.stop()


def test_a_lock_file_that_cannot_be_written_releases_the_lock(directory: Path) -> None:
    daemon = _daemon(directory)
    daemon._paths.ensure()
    open_before = set(os.listdir("/dev/fd"))
    with no_room_in_files(), pytest.raises(OSError, match="File too large"):
        daemon.start()

    assert set(os.listdir("/dev/fd")) == open_before
    _assert_released(daemon)


def test_a_daemon_started_again_stops_cleanly(directory: Path) -> None:
    daemon = _daemon(directory, _config(directory, upstreams=("alpha",)))
    daemon.start()
    daemon.stop()

    daemon.start()
    try:
        assert "result" in _request(daemon.socket_path, "broker/health")
        client = _running_client(daemon, "alpha")
    finally:
        daemon.stop()

    assert client.status == "configured"
    assert _logged_events(daemon).count("daemon.stopped") == 2
    _assert_released(daemon)


SERVE_UNTIL_INTERRUPTED = """
from pathlib import Path
import signal
import sys

from mcp_broker.daemon import BrokerDaemon

# A parent that ignores SIGINT would otherwise pass that on.
signal.signal(signal.SIGINT, signal.default_int_handler)
BrokerDaemon(runtime_root=Path(sys.argv[1]), socket_path=Path(sys.argv[2])).serve_forever()
"""


def test_an_interrupted_serve_forever_stops_the_daemon(directory: Path) -> None:
    daemon = _daemon(directory)
    source = str(Path(mcp_broker.__file__).parents[1])
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            SERVE_UNTIL_INTERRUPTED,
            str(daemon.runtime_root),
            str(daemon.socket_path),
        ],
        # A child given its own path keeps the guard on the signals it sends.
        env=os.environ | {"PYTHONPATH": signal_guard.child_pythonpath(source)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        pause = threading.Event()
        while not daemon.socket_path.exists() and time.monotonic() < deadline:
            pause.wait(0.02)
        assert "result" in _request(daemon.socket_path, "broker/health")

        process.send_signal(signal.SIGINT)
        process.wait(timeout=10)

        _assert_released(daemon)
    finally:
        process.kill()
        process.wait(timeout=5)
