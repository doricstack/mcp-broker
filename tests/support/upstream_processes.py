"""Real processes in the states upstream teardown has to cope with."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from tests.support.signal_guard import MARKER_NAME

from mcp_broker.process_marker import MARKER_VARIABLE
from mcp_broker.process_table import wait_for_exit

# What a child whose environment a test reads may inherit: the run's marker,
# which lets the signal guard end it, and PATH. A failed comparison prints the
# whole environment, and the session's credentials must not be in it.
_INHERITED = (MARKER_NAME, "PATH")


def run_environment(**variables: str) -> dict[str, str]:
    """The environment for a child whose environment a test will read."""
    env = {name: os.environ[name] for name in _INHERITED if name in os.environ}
    env.update(variables)
    return env


_SLEEP = "import time; time.sleep(30)"

# The leader exits at once; its child keeps the leader's stdout open.
_LEAVES_STDOUT_OPEN = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {_SLEEP!r}])"

# The holder starts a member of the leader's group, then leaves for a session of
# its own and never collects it.
_HOLDER = f"""
import os, subprocess, sys, time
quiet = subprocess.DEVNULL
member = subprocess.Popen([sys.executable, '-c', {_SLEEP!r}],
                          stdin=quiet, stdout=quiet, stderr=quiet)
os.setsid()
with open(sys.argv[1] + '.all', 'a') as handle:
    handle.write(f'{{member.pid}} {{os.getpid()}} ')
with open(sys.argv[1] + '.next', 'w') as handle:
    handle.write(f'{{member.pid}} {{os.getpid()}}')
os.replace(sys.argv[1] + '.next', sys.argv[1])
time.sleep(30)
"""

_LEADER_IGNORING_SIGTERM = """
import signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
quiet = subprocess.DEVNULL
subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]],
                 stdin=quiet, stdout=quiet, stderr=quiet)
time.sleep(30)
"""


def _spawn(
    code: str,
    *args: str,
    leads_session: bool,
    env: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=leads_session,
        env=env,
    )


def _end(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.kill()
    process.wait(timeout=5)
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            stream.close()


@contextmanager
def running_leader() -> Iterator[subprocess.Popen[bytes]]:
    """A running child that leads a session, as the broker spawns an upstream."""
    process = _spawn(_SLEEP, leads_session=True)
    try:
        yield process
    finally:
        _end(process)


@contextmanager
def marked_leader(
    marker: str, ahead: dict[str, str] | None = None
) -> Iterator[subprocess.Popen[bytes]]:
    """A running session leader started with an upstream's marker.

    The marker is the last variable of its environment, after those in `ahead`.
    Yielded once its program runs: the kernel shows no environment for a process
    still in the exec that started it.
    """
    env = run_environment(**(ahead or {}))
    env[MARKER_VARIABLE] = marker
    process = _spawn(f"print('running', flush=True); {_SLEEP}", leads_session=True, env=env)
    try:
        assert process.stdout is not None
        # A child that stalls before it prints fails the test instead of hanging it.
        ready, _, _ = select.select([process.stdout], [], [], 10)
        assert ready, "the marked leader did not start within 10 s"
        assert process.stdout.readline() == b"running\n"
        yield process
    finally:
        _end(process)


def finished_pid() -> int:
    """The number of a child that has exited and been collected."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=10)
    return process.pid


@contextmanager
def child_that_leads_no_group() -> Iterator[subprocess.Popen[bytes]]:
    """A running child no group is numbered after, so every group signal misses it."""
    process = _spawn(_SLEEP, leads_session=False)
    try:
        yield process
    finally:
        _end(process)


@contextmanager
def exited_leader() -> Iterator[subprocess.Popen[bytes]]:
    """A session leader that has exited and has not been collected."""
    process = _spawn("pass", leads_session=True)
    try:
        assert wait_for_exit(process, 5)
        yield process
    finally:
        _end(process)


@contextmanager
def exited_leader_with_open_stdout() -> Iterator[subprocess.Popen[bytes]]:
    """An exited, uncollected leader whose stdout never reaches its end."""
    process = _spawn(_LEAVES_STDOUT_OPEN, leads_session=True)
    try:
        assert wait_for_exit(process, 5)
        yield process
    finally:
        # The uncollected leader still holds the group number, so it is ours.
        _signal_if_present(os.killpg, process.pid)
        _end(process)


@contextmanager
def leader_whose_group_outlives_sigkill(
    directory: Path,
) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """A leader that ignores SIGTERM, and a group member SIGKILL cannot remove.

    The killed member stays listed in the group until its parent collects it, and
    its parent is outside the group and never does.
    """
    marker = directory / "unreaped-member.pids"
    process = _spawn(_LEADER_IGNORING_SIGTERM, str(marker), _HOLDER, leads_session=True)
    member = holder = 0
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        member, holder = (int(part) for part in marker.read_text(encoding="utf-8").split())
        yield process, member
    finally:
        for pid in (member, holder):
            if pid:
                _signal_if_present(os.kill, pid)
        _end(process)


@contextmanager
def upstream_leaving_a_member(
    directory: Path,
) -> Iterator[tuple[list[str], Callable[[], None]]]:
    """Arguments for an upstream whose group keeps a member SIGKILL cannot remove.

    They come with a wait that returns once the latest start has its member.
    """
    marker = directory / "upstream-member.pids"
    everyone = Path(f"{marker}.all")

    def wait_for_member() -> None:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        marker.unlink()

    try:
        yield ["-c", _LEADER_IGNORING_SIGTERM, str(marker), _HOLDER], wait_for_member
    finally:
        if everyone.exists():
            for pid in everyone.read_text(encoding="utf-8").split():
                _signal_if_present(os.kill, int(pid))


def _signal_if_present(send: Callable[[int, int], None], number: int) -> None:
    try:
        send(number, signal.SIGKILL)
    except (PermissionError, ProcessLookupError):
        return
