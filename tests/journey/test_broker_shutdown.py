"""Shutting down leaves nothing running, and hides no failure on the way."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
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
from mcp_broker import daemon_cli
from mcp_broker.break_glass import BreakGlassStore
from mcp_broker.config import BrokerConfig, BrokerSettings, RuntimeConfig, UpstreamConfig
from mcp_broker.daemon import BrokerDaemon
from mcp_broker.runtime_reaper import RuntimePaths
from mcp_broker.upstream_process import UpstreamProcessSupervisor
from mcp_broker.upstream_state import UpstreamState
from mcp_broker.upstream_stdio import (
    StdioUpstreamError,
    StdioUpstreamProcess,
    UpstreamEventLogger,
)
from tests.support import signal_guard
from tests.support.gated_daemon import gated_daemon, let_go, started, wait_until_reached
from tests.support.gated_mcp_server import HOLD_STOP, STOP
from tests.support.upstream_processes import upstream_leaving_a_member

pytestmark = pytest.mark.journey

# An upstream that stays up until its input closes or it is signalled.
WAITING_UPSTREAM = "import sys; sys.stdin.read()"
# A supervisor gives its process no input, so this one waits on the clock.
SLEEPING_UPSTREAM = "import time; time.sleep(60)"


@pytest.fixture
def directory() -> Iterator[Path]:
    # A Unix socket path has a short length limit, so tmp_path is too deep.
    with tempfile.TemporaryDirectory(prefix="mb-shutdown-", dir="/tmp") as name:
        yield Path(name)


def _upstream(
    name: str = "worker",
    source: str = WAITING_UPSTREAM,
    arguments: list[str] | None = None,
) -> UpstreamConfig:
    return UpstreamConfig(
        name=name,
        command=sys.executable,
        args=arguments or ["-c", source],
        mode="shared",
        tool_prefix=name,
    )


def _config(directory: Path, *upstreams: str) -> BrokerConfig:
    root = directory / "runtime"
    return BrokerConfig(
        runtime=RuntimeConfig(
            root, directory / "broker.sock", root / "logs", root / "state", root / "secrets"
        ),
        broker=BrokerSettings(),
        profiles={},
        upstreams={name: _upstream(name) for name in upstreams},
    )


def _daemon(directory: Path, *upstreams: str) -> BrokerDaemon:
    return BrokerDaemon(
        runtime_root=directory / "runtime",
        socket_path=directory / "broker.sock",
        broker_config=_config(directory, *upstreams),
    )


def _running_client(daemon: BrokerDaemon, name: str) -> StdioUpstreamProcess:
    client = cast(StdioUpstreamProcess, daemon._stdio_client(name, session_id=None))
    client.ensure_running()
    return client


def _client(
    tmp_path: Path,
    arguments: list[str] | None = None,
    event_logger: UpstreamEventLogger | None = None,
) -> StdioUpstreamProcess:
    return StdioUpstreamProcess(
        _upstream(arguments=arguments),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=RuntimePaths.from_root(tmp_path / "runtime"),
        event_logger=event_logger,
    )


def _end(process: subprocess.Popen[bytes] | None) -> None:
    """Test cleanup: end whatever a failing assertion left running."""
    if process is not None and process.poll() is None:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def _events(daemon: BrokerDaemon) -> list[dict[str, object]]:
    return [json.loads(line) for line in daemon.log_path.read_text().splitlines()]


def _health(socket_path: Path) -> dict[str, object]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(socket_path))
        client.sendall(b'{"id": 1, "method": "broker/health"}\n')
        return json.loads(client.makefile("rb").readline())


def test_sigterm_stops_the_daemon_through_its_own_cleanup(directory: Path) -> None:
    daemon = _daemon(directory)
    source_root = str(Path(mcp_broker.__file__).resolve().parents[1])
    command = [
        sys.executable, "-m", "mcp_broker.daemon", "serve",
        "--runtime-root", str(daemon.runtime_root),
        "--socket-path", str(daemon.socket_path),
    ]
    # A child given its own path keeps the guard on the signals it sends.
    env = {**os.environ, "PYTHONPATH": signal_guard.child_pythonpath(source_root)}
    with subprocess.Popen(command, env=env) as served:
        try:
            deadline = time.monotonic() + 20
            while not daemon.status_snapshot_path.is_file() and time.monotonic() < deadline:
                assert served.poll() is None
                time.sleep(0.05)
            assert "result" in _health(daemon.socket_path)

            served.send_signal(signal.SIGTERM)

            assert served.wait(timeout=20) == 0
        finally:
            served.kill()

    assert not daemon.socket_path.exists()
    assert json.loads(daemon.status_snapshot_path.read_text())["status"] == "stopped"
    assert "daemon.stopped" in [event["event"] for event in _events(daemon)]


@contextmanager
def _sigterm_handled_by(daemon: BrokerDaemon) -> Iterator[None]:
    """The handler `serve` installs, for real signals sent to this process."""
    previous = signal.signal(signal.SIGTERM, daemon_cli._sigterm_handler(daemon))
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_a_sigterm_during_a_stop_does_not_cut_the_cleanup_short(directory: Path) -> None:
    daemon = gated_daemon(directory, HOLD_STOP)
    daemon.start()
    client = cast(StdioUpstreamProcess, daemon._stdio_client("ps", session_id="s1"))
    # A reply means the upstream is up and ready for the stop signal.
    client.list_tools(timeout_seconds=5)
    process = client._process

    def signal_while_the_upstream_stops() -> None:
        wait_until_reached(directory, STOP)
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.2)
        let_go(directory, STOP)

    try:
        with _sigterm_handled_by(daemon):
            sender, outcome = started(signal_while_the_upstream_stops)
            daemon.stop()
            sender.join(timeout=10)

        assert outcome == [None]
        assert process is not None and process.poll() == 0
        assert not daemon.socket_path.exists()
        assert json.loads(daemon.status_snapshot_path.read_text())["status"] == "stopped"
    finally:
        let_go(directory, STOP)
        daemon.stop()
        _end(process)


def test_a_sigterm_after_a_stop_request_leaves_the_stop_to_finish(directory: Path) -> None:
    daemon = _daemon(directory)
    daemon.start()
    try:
        with _sigterm_handled_by(daemon):
            daemon._handle_request({"id": 1, "method": "broker/stop"})
            # Raising here would cut short the cleanup that is now due.
            signal.raise_signal(signal.SIGTERM)
    finally:
        daemon.stop()

    assert not daemon.socket_path.exists()


def test_a_daemon_undoing_a_failed_start_ignores_sigterm(directory: Path) -> None:
    daemon = _daemon(directory)
    # A directory where the socket belongs makes the start fail for real.
    daemon.socket_path.mkdir()
    with pytest.raises(OSError):
        daemon.start()

    with _sigterm_handled_by(daemon):
        signal.raise_signal(signal.SIGTERM)

    assert daemon.stopping


def test_serving_puts_the_old_sigterm_handler_back(directory: Path) -> None:
    (directory / "broker.sock").mkdir()
    before = signal.getsignal(signal.SIGTERM)

    with pytest.raises(OSError):
        daemon_cli.main(
            [
                "serve",
                "--runtime-root", str(directory / "runtime"),
                "--socket-path", str(directory / "broker.sock"),
            ]
        )

    assert signal.getsignal(signal.SIGTERM) == before


def test_a_client_closed_for_shutdown_cannot_start_a_process_again(tmp_path: Path) -> None:
    client = _client(tmp_path)
    client.ensure_running()
    process = client._process
    try:
        client.close()

        with pytest.raises(StdioUpstreamError, match="upstream is shut down: worker"):
            client.call_tool("search", {}, timeout_seconds=5)
        assert client.status == "configured"
    finally:
        _end(process)


def test_a_client_held_across_daemon_shutdown_stays_shut(directory: Path) -> None:
    daemon = _daemon(directory, "alpha")
    daemon.start()
    try:
        client = _running_client(daemon, "alpha")
    finally:
        daemon.stop()

    try:
        with pytest.raises(StdioUpstreamError, match="upstream is shut down: alpha"):
            client.ensure_running()
    finally:
        client.stop()


def test_a_shutdown_during_a_start_ends_the_new_process(tmp_path: Path) -> None:
    spawned: list[subprocess.Popen[bytes]] = []

    def close_as_the_start_begins(event: str, _name: str, _fields: dict[str, object]) -> None:
        if event == "upstream.start":
            closer = threading.Thread(target=client.close)
            closer.start()
            closer.join(timeout=10)
        if event == "upstream.kill" and client._process is not None:
            spawned.append(client._process)

    client = _client(tmp_path, event_logger=close_as_the_start_begins)
    try:
        with pytest.raises(StdioUpstreamError, match="upstream is shut down: worker"):
            client.ensure_running()

        assert spawned[0].wait(timeout=5) is not None
        assert client.status == "configured"
    finally:
        for process in spawned:
            _end(process)


def test_a_stop_does_not_forget_a_process_started_after_it_began(tmp_path: Path) -> None:
    replace_once: list[bool] = []

    def start_during_the_stop(event: str, _name: str, fields: dict[str, object]) -> None:
        if replace_once and fields.get("reason") == "final_cleanup":
            replace_once.clear()
            client._start()

    client = _client(tmp_path, event_logger=start_during_the_stop)
    client.ensure_running()
    first = client._process
    replace_once.append(True)
    replacement = None
    try:
        client.stop()
        replacement = client._process

        assert replacement is not None and replacement is not first
        assert client.status == "running"
        record = client._process_metadata_path
        assert record is not None
        assert json.loads(record.read_text())["pid"] == replacement.pid
    finally:
        client.stop()
        _end(first)
        _end(replacement)


def test_the_record_of_a_surviving_group_outlives_the_next_start(tmp_path: Path) -> None:
    records = RuntimePaths.from_root(tmp_path / "runtime").upstream_pid_dir
    with upstream_leaving_a_member(tmp_path) as (arguments, wait_for_member):
        client = _client(tmp_path, arguments=arguments)
        client.ensure_running()
        wait_for_member()
        survivor = client.pid
        assert client.stop(timeout_seconds=0.2)
        client.ensure_running()
        current = client._process
        try:
            wait_for_member()
            [kept] = records.glob("worker.orphan.*.json")
            assert json.loads(kept.read_text())["pid"] == survivor
            assert current is not None
            assert json.loads((records / "worker.json").read_text())["pid"] == current.pid
        finally:
            client.stop(timeout_seconds=0.2)
            _end(current)


def test_a_daemon_that_never_started_leaves_the_live_one_alone(directory: Path) -> None:
    live = _daemon(directory)
    live.start()
    try:
        bystander = _daemon(directory)

        bystander.stop()

        paths = RuntimePaths.from_root(live.runtime_root)
        assert (paths.socket_owner_dir / f"{live.socket_path.name}.json").is_file()
        assert "result" in _health(live.socket_path)
        assert json.loads(live.status_snapshot_path.read_text())["status"] == "running"
    finally:
        live.stop()


def test_every_upstream_that_fails_to_stop_is_logged(directory: Path) -> None:
    daemon = _daemon(directory, "alpha", "beta")
    daemon.start()
    clients: list[StdioUpstreamProcess] = []
    try:
        for name in ("alpha", "beta"):
            client = _running_client(daemon, name)
            clients.append(client)
            # A directory where the record belongs makes removing it fail.
            record = client._process_metadata_path
            assert record is not None
            record.unlink()
            record.mkdir()
    finally:
        daemon.stop()

    failed = [e["upstream"] for e in _events(daemon) if e["event"] == "upstream.stop_error"]
    assert sorted(cast(list[str], failed)) == ["alpha", "beta"]


def test_a_start_failure_survives_a_failing_rollback(tmp_path: Path) -> None:
    def refuse_stop_event(event: str, _name: str, _fields: dict[str, object]) -> None:
        if event == "upstream.stop":
            raise OSError("log full")

    def never_ready() -> bool:
        raise RuntimeError("never ready")

    supervisor = UpstreamProcessSupervisor(
        _upstream(source=SLEEPING_UPSTREAM), tmp_path / "state", event_logger=refuse_stop_event
    )

    with pytest.raises(RuntimeError, match="never ready") as raised:
        supervisor.start(ready_check=never_ready)

    assert type(raised.value.__cause__) is OSError
    assert supervisor.state is UpstreamState.BACKOFF
    assert supervisor.pid is None


def test_a_daemon_start_failure_survives_a_failing_rollback(directory: Path) -> None:
    # Too long for a Unix socket, so binding it fails.
    daemon = BrokerDaemon(
        runtime_root=directory / "runtime", socket_path=directory / ("s" * 120)
    )
    snapshot = daemon.status_snapshot_path
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text("left by an earlier run", encoding="utf-8")
    # The rollback records "stopped", and a directory cannot be read as the
    # break-glass pointer. Unlike a file mode, that stops root too.
    BreakGlassStore(snapshot.parent).active_pointer.mkdir(parents=True)

    with pytest.raises(OSError, match="path too long") as raised:
        daemon.start()

    assert type(raised.value.__cause__) is IsADirectoryError
    assert snapshot.read_text(encoding="utf-8") == "left by an earlier run"
