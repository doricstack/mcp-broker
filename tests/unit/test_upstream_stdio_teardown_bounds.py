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
from mcp_broker.upstream_stdio import StdioUpstreamProcess, UpstreamEventLogger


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
