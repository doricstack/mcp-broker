"""A descendant that takes its own group is stopped and reaped with its upstream."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Callable

import pytest

from mcp_broker import process_table, runtime_reaper
from mcp_broker.config import UpstreamConfig
from mcp_broker.process_marker import MARKER_VARIABLE
from mcp_broker.upstream_process import UpstreamProcessSupervisor
from mcp_broker.upstream_stdio import StdioUpstreamProcess


pytestmark = pytest.mark.journey

MARK = "stray-stop-upstream"

# The leader starts one child in a new group of the same session, then waits.
LEADER = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                         preexec_fn=os.setpgrp,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open(sys.argv[1] + '.next', 'w') as handle:
    handle.write(str(child.pid))
os.replace(sys.argv[1] + '.next', sys.argv[1])
time.sleep(30)
"""


def _until(condition: Callable[[], bool], seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def _is_gone(pid: int) -> bool:
    """Exited, whether or not its parent has collected it yet."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        pass
    else:
        return stat[stat.rindex(")") + 2] == "Z"
    done = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, check=False, text=True
    )
    return done.stdout.strip() == "" or done.stdout.strip().startswith("Z")


def _child_of(marker: Path) -> int:
    assert _until(marker.exists)
    return int(marker.read_text(encoding="utf-8"))


def _kill_leftover(pid: int) -> None:
    if pid and not _is_gone(pid):
        # It can exit between the check and the signal.
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def _upstream(marker: Path) -> UpstreamConfig:
    return UpstreamConfig(
        name="strays",
        command=sys.executable,
        args=["-c", LEADER, str(marker)],
        mode="shared",
        enabled=True,
    )


def test_supervisor_stop_ends_a_child_that_left_the_group(tmp_path: Path) -> None:
    marker = tmp_path / "child.pid"
    supervisor = UpstreamProcessSupervisor(
        upstream=_upstream(marker), runtime_state_dir=tmp_path / "state"
    )
    child_pid = 0
    try:
        supervisor.start()
        child_pid = _child_of(marker)

        supervisor.stop(timeout_seconds=2)

        assert _until(lambda: _is_gone(child_pid))
        assert supervisor.status != "running"
    finally:
        _kill_leftover(child_pid)


def test_stdio_stop_ends_a_child_that_left_the_group(tmp_path: Path) -> None:
    marker = tmp_path / "child.pid"
    client = StdioUpstreamProcess(_upstream(marker), runtime_state_dir=tmp_path / "state")
    # The process the client would hold after start, without the MCP handshake.
    client._process = subprocess.Popen(
        [sys.executable, "-c", LEADER, str(marker)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    child_pid = 0
    try:
        child_pid = _child_of(marker)

        assert client.stop() == ()

        assert _until(lambda: _is_gone(child_pid))
    finally:
        _kill_leftover(child_pid)


def test_reaper_kills_a_stray_left_after_its_group_emptied(tmp_path: Path) -> None:
    marker = tmp_path / "child.pid"
    leader = subprocess.Popen(
        [sys.executable, "-c", LEADER, str(marker)],
        env={**os.environ, MARKER_VARIABLE: MARK},
        start_new_session=True,
    )
    broker = subprocess.Popen([sys.executable, "-c", "pass"])
    child_pid = 0
    try:
        child_pid = _child_of(marker)
        paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
        metadata = runtime_reaper.write_process_metadata(
            paths,
            name="strays",
            pid=leader.pid,
            process_group_id=leader.pid,
            broker_pid=broker.pid,
            marker=MARK,
        )
        broker.wait(timeout=5)
        leader.kill()
        leader.wait(timeout=5)

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report.killed_orphans == ("strays",)
        assert _until(lambda: _is_gone(child_pid))
        assert not metadata.exists()
    finally:
        _kill_leftover(child_pid)
        leader.kill()
        leader.wait(timeout=5)


def test_reaper_leaves_a_group_whose_number_another_process_now_holds(tmp_path: Path) -> None:
    # Marked like the upstream, so the start time alone is what protects it.
    stranger = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        env={**os.environ, MARKER_VARIABLE: MARK},
        start_new_session=True,
    )
    broker = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        paths = runtime_reaper.RuntimePaths.from_root(tmp_path / "runtime")
        metadata = runtime_reaper.write_process_metadata(
            paths,
            name="gone",
            pid=stranger.pid,
            process_group_id=stranger.pid,
            broker_pid=broker.pid,
            marker=MARK,
        )
        broker.wait(timeout=5)
        recorded = metadata.read_text(encoding="utf-8")
        live = runtime_reaper.process_start_time(stranger.pid)
        assert live is not None and f'"start_time": "{live}"' in recorded
        # The record names an earlier holder of the number.
        earlier = "utc:" if live.startswith("utc:") else ""
        metadata.write_text(
            recorded.replace(f'"start_time": "{live}"', f'"start_time": "{earlier}1"'),
            encoding="utf-8",
        )

        report = runtime_reaper.RuntimeReaper(paths).reap()

        assert report.killed_orphans == ()
        assert report.stale_pidfiles == ("gone",)
        assert stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait(timeout=5)


def test_a_group_signal_never_reaches_the_brokers_own_session() -> None:
    assert process_table.session_strays(os.getsid(0)) == ()
