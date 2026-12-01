"""The one place that reads ps and signals processes, on macOS and Linux.

A broker child leads a session of its own, so its pid is also its group id. The
kernel issues that number to nobody else while the child is uncollected or a
member of the group lives, so exits are read here without collecting the child.
"""

from __future__ import annotations

import errno
import os
import select
import signal
import subprocess
import threading
import time
from typing import Any, Callable


StrayLister = Callable[[int], tuple[int, ...]]

_EXIT_POLL_SECONDS = 0.01


def run_ps(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
    """Run ps under a fixed locale and time zone: both change the text it prints."""
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"},
        **options,
    )


def group_rows(
    process_group_id: int,
    columns: tuple[str, ...] = (),
) -> list[list[str]] | None:
    """`pid pgid <columns>` for each member of the group.

    None when ps failed or the host has none to start.

    `ps -g` selects by process group on macOS but by session on Linux, so every
    process is listed and filtered here.
    """
    command = ["ps", "-A", "-o", "pid=", "-o", "pgid="]
    for column in columns:
        command += ["-o", column]
    try:
        result = run_ps(command)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    rows: list[list[str]] = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if fields and _is_member(int(fields[0]), int(fields[1]), process_group_id):
            rows.append(fields)
    return rows


def group_members(process_group_id: int) -> tuple[int, ...]:
    """The pids still in the group.

    When ps fails the kernel is asked whether the group has anyone, and its
    leader's number stands for them. A stray that left the group cannot be found
    without a listing.
    """
    rows = group_rows(process_group_id)
    if rows is None:
        return (process_group_id,) if _group_exists(process_group_id) else ()
    return tuple(int(fields[0]) for fields in rows)


def wait_for_empty_group(process_group_id: int, timeout_seconds: float) -> tuple[int, ...]:
    """The members still listed once the group has had that long to empty."""
    deadline = time.monotonic() + timeout_seconds
    pause = threading.Event()
    while members := group_members(process_group_id):
        remaining = max(0.0, deadline - time.monotonic())
        if not remaining:
            break
        pause.wait(timeout=min(remaining, _EXIT_POLL_SECONDS))
    return members


def live_members(process_group_id: int) -> tuple[int, ...] | None:
    """The members that have not exited. None when ps could not list them."""
    rows = group_rows(process_group_id, ("stat=",))
    if rows is None:
        return None
    return tuple(int(fields[0]) for fields in rows if not fields[2].startswith("Z"))


def session_strays(process_group_id: int) -> tuple[int, ...]:
    """Members that took a group of their own, which a group signal misses.

    The broker's own session is never listed. Empty when ps failed.
    """
    if process_group_id == os.getsid(0):
        return ()
    rows = group_rows(process_group_id) or []
    return tuple(int(fields[0]) for fields in rows if int(fields[1]) != process_group_id)


def signal_group(
    process_group_id: int,
    sig: signal.Signals,
    *,
    strays: StrayLister | None = None,
) -> None:
    """Signal everything `group_members` counts."""
    try:
        os.killpg(process_group_id, sig)
    except (PermissionError, ProcessLookupError):
        pass
    for pid in (strays or session_strays)(process_group_id):
        _signal_stray(pid, process_group_id, sig)


def signal_child_group(process: subprocess.Popen[bytes], sig: signal.Signals) -> bool:
    """Signal the group a child leads. False when its number now names someone else.

    A collected child's number that a live process holds belongs to that process.
    """
    if process.returncode is not None and process_exists(process.pid):
        return False
    signal_group(process.pid, sig)
    return True


def stop_running_child(
    process: subprocess.Popen[bytes],
    *,
    term_wait_seconds: float,
    kill_wait_seconds: float,
    on_escalate: Callable[[], None],
) -> bool:
    """SIGTERM the child's group, then SIGKILL it. True once the child has exited."""
    signal_child_group(process, signal.SIGTERM)
    if wait_for_exit(process, term_wait_seconds):
        return True
    on_escalate()
    signal_child_group(process, signal.SIGKILL)
    return wait_for_exit(process, kill_wait_seconds)


def collect_exited_child(process: subprocess.Popen[bytes], wait_seconds: float) -> None:
    """End what an exited leader left in its group, then collect it."""
    signal_child_group(process, signal.SIGKILL)
    process.wait(timeout=wait_seconds)


def child_exited(process: subprocess.Popen[bytes]) -> bool:
    """Whether the child has exited, without collecting it."""
    if process.returncode is not None:
        return True
    try:
        # macOS interpreters before Python 3.13 have no waitid.
        if not hasattr(os, "waitid"):
            return _kqueue_exited(process.pid)
        flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
        return os.waitid(os.P_PID, process.pid, flags) is not None
    except ChildProcessError:
        # Collected elsewhere: there is no number left to hold.
        return process.poll() is not None


def wait_for_exit(process: subprocess.Popen[bytes], timeout_seconds: float) -> bool:
    """True once the child has exited, waiting that long, without collecting it."""
    deadline = time.monotonic() + timeout_seconds
    pause = threading.Event()
    while not child_exited(process):
        remaining = max(0.0, deadline - time.monotonic())
        if not remaining:
            return False
        pause.wait(timeout=min(remaining, _EXIT_POLL_SECONDS))
    return True


def process_exists(pid: int) -> bool:
    """Whether any process, exited but uncollected included, holds this number."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _group_exists(process_group_id: int) -> bool:
    """Whether the kernel knows any member of the group, one of another user included."""
    try:
        os.killpg(process_group_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kqueue_exited(pid: int, note: int | None = None) -> bool:
    """`child_exited` through kqueue. ChildProcessError once the child is collected.

    A question the kernel cannot take is not an exit.
    """
    try:
        queue = select.kqueue()
        try:
            watch = select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD,
                fflags=select.KQ_NOTE_EXIT if note is None else note,
            )
            events = queue.control([watch], 1, 0)
        finally:
            queue.close()
    except OSError:
        return False
    if not events:
        return False
    # Watching an exited child fails with "no such process"; other errors say nothing.
    if events[0].flags & select.KQ_EV_ERROR and events[0].data != errno.ESRCH:
        return False
    # An exited child and a collected one answer alike; only the first holds its number.
    if not process_exists(pid):
        raise ChildProcessError(f"child already collected: {pid}")
    return True


def _signal_stray(pid: int, session_id: int, sig: signal.Signals) -> None:
    """Signal a listed stray only while its number still names a session member.

    The listing is older than the signal, so the session is asked again here.
    """
    try:
        if os.getsid(pid) == session_id:
            os.kill(pid, sig)
    except (PermissionError, ProcessLookupError):
        return


def _is_member(pid: int, listed_group: int, process_group_id: int) -> bool:
    """True for the group, and for the session an upstream leads.

    A descendant can take a group of its own and stay in that session.
    """
    if listed_group == process_group_id:
        return True
    try:
        return os.getsid(pid) == process_group_id
    except OSError:
        return False
