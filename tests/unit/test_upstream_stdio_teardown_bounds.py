"""Ending a stdio upstream never waits without end."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from tests.support.upstream_processes import child_that_leads_no_group

from mcp_broker.config import UpstreamConfig
from mcp_broker.process_table import wait_for_exit
from mcp_broker.runtime_reaper import RuntimePaths
from mcp_broker.upstream_stdio import StdioUpstreamProcess, UpstreamEventLogger
from mcp_broker.upstream_stdio import StdioUpstreamError


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]

# Holds the upstream's stderr from outside its session, where no stop can reach
# it, until the test releases it.
_HOLDER = """
import pathlib, sys, time
release = pathlib.Path(sys.argv[1])
pathlib.Path(sys.argv[2]).write_text("holding")
deadline = time.monotonic() + 30
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
"""

_LEADER = """
import pathlib, subprocess, sys, time
subprocess.Popen(
    [sys.executable, "-c", sys.argv[1], sys.argv[2], sys.argv[3]],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    start_new_session=True,
)
while not pathlib.Path(sys.argv[3]).exists():
    time.sleep(0.01)
time.sleep(float(sys.argv[4]))
"""


def _client(
    tmp_path: Path,
    *args: str,
    event_logger: UpstreamEventLogger | None = None,
) -> StdioUpstreamProcess:
    return StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable, args=list(args)),
        runtime_state_dir=tmp_path / "state",
        event_logger=event_logger,
    )


def _appears(path: Path) -> bool:
    deadline = time.monotonic() + 10
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return path.exists()


def _finished_thread() -> threading.Thread:
    thread = threading.Thread(target=int)
    thread.start()
    thread.join()
    return thread


def test_reading_health_never_rewrites_the_abandoned_readers(tmp_path: Path) -> None:
    # Health takes no lock, so a rewrite could lose a reader a stop is recording.
    client = _client(tmp_path)
    finished = _finished_thread()
    client._abandoned_drainers.append(finished)
    held = client._abandoned_drainers

    assert "abandoned_stderr_drainers" not in client.health_snapshot()

    assert client._abandoned_drainers is held
    assert held == [finished]


@pytest.mark.parametrize(
    ("teardown", "leader_lives_for"),
    [("stop", "30"), ("_discard_exited_process", "0")],
    ids=["stop", "restart-after-exit"],
)
def test_teardown_returns_while_an_escaped_process_still_holds_stderr(
    tmp_path: Path,
    teardown: str,
    leader_lives_for: str,
) -> None:
    release = tmp_path / "release"
    holding = tmp_path / "holding"
    events: list[tuple[str, str, dict[str, object]]] = []
    client = _client(
        tmp_path,
        "-c",
        _LEADER,
        _HOLDER,
        str(release),
        str(holding),
        leader_lives_for,
        event_logger=lambda event, name, fields: events.append((event, name, fields)),
    )
    client._start()
    process = client._process
    drainer = client._stderr_drainer
    assert process is not None
    assert drainer is not None
    client._abandoned_drainers.append(_finished_thread())
    ender = threading.Thread(target=getattr(client, teardown), daemon=True)
    try:
        assert _appears(holding)
        if teardown == "_discard_exited_process":
            assert wait_for_exit(process, 10)
        ender.start()
        ender.join(timeout=10)

        assert not ender.is_alive()
        assert client.pid is None
        assert process.stdin is not None and process.stdin.closed
        assert process.stdout is not None and process.stdout.closed
        abandoned = ("upstream.stderr_abandoned", "fake", {"abandoned_stderr_drainers": 1})
        assert events.count(abandoned) == 1
        assert client.health_snapshot()["abandoned_stderr_drainers"] == 1
        # Recording a reader dropped the one that had since finished.
        assert client._abandoned_drainers == [drainer]
    finally:
        release.write_text("go", encoding="utf-8")
        if ender.ident is None:
            client.stop()
        else:
            ender.join(timeout=10)
    # The pipe reached its end, and the drainer that owned it closed it.
    drainer.join(timeout=10)
    assert not drainer.is_alive()
    assert process.stderr is not None and process.stderr.closed
    assert "abandoned_stderr_drainers" not in client.health_snapshot()


def test_discarding_a_leader_that_is_still_running_gives_up_after_the_kill_wait(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path)

    with child_that_leads_no_group() as running:
        client._process = running
        with pytest.raises(subprocess.TimeoutExpired):
            client._discard_exited_process()
        client._process = None


_STAYS = "import time; time.sleep(30)"


def _recorded_client(
    tmp_path: Path, event_logger: UpstreamEventLogger | None = None
) -> StdioUpstreamProcess:
    return StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable, args=["-c", _STAYS]),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=RuntimePaths.from_root(tmp_path / "runtime"),
        event_logger=event_logger,
    )


def _records(tmp_path: Path) -> list[Path]:
    return list(RuntimePaths.from_root(tmp_path / "runtime").upstream_pid_dir.glob("*.json"))


def test_a_retired_client_refuses_every_later_start(tmp_path: Path) -> None:
    client = _client(tmp_path, "-c", _STAYS)

    assert client.retire_if_idle(None, now=time.monotonic()) is True

    try:
        with pytest.raises(StdioUpstreamError, match="shut down"):
            client.ensure_running()
        assert client.pid is None
    finally:
        client.stop()


@pytest.mark.parametrize(("now", "retired"), [(129.9, False), (130.0, True)])
def test_a_client_is_retired_once_its_idle_limit_is_reached(
    tmp_path: Path, now: float, retired: bool
) -> None:
    client = _client(tmp_path)
    client.record_activity(monotonic_seconds=100.0)

    assert client.retire_if_idle(30.0, now=now) is retired


def test_a_stop_that_fails_before_the_group_answers_keeps_the_record(tmp_path: Path) -> None:
    def refuse_the_kill_event(event: str, _name: str, _fields: dict[str, object]) -> None:
        if event == "upstream.kill":
            raise OSError("event log is full")

    client = _recorded_client(tmp_path, refuse_the_kill_event)
    client._start()
    process = client._process
    assert process is not None
    assert len(_records(tmp_path)) == 1

    with pytest.raises(OSError, match="event log is full"):
        client.stop()

    # The next reaper needs the record; everything else is released.
    assert len(_records(tmp_path)) == 1
    assert client.pid is None
    assert process.returncode is not None
    assert process.stdin is not None and process.stdin.closed


def test_a_stop_that_ends_the_group_removes_the_record(tmp_path: Path) -> None:
    client = _recorded_client(tmp_path)
    client._start()

    assert client.stop() == ()

    assert _records(tmp_path) == []


def test_discarding_an_exited_leader_removes_its_record(tmp_path: Path) -> None:
    client = _recorded_client(tmp_path)
    client._start()
    process = client._process
    assert process is not None
    process.kill()
    assert wait_for_exit(process, 10)

    client._discard_exited_process()

    assert client.pid is None
    assert _records(tmp_path) == []
