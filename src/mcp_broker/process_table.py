"""The one place that reads ps and signals processes, on macOS and Linux.

A broker child leads a session of its own, so its pid is also its group id. The
kernel issues that number to nobody else while the child is uncollected or a
member of the group lives, so exits are read here without collecting the child.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import errno
import os
import select
import signal
import subprocess
import sys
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


# How long one ps listing may take before the group is called unlisted.
LISTING_TIMEOUT_SECONDS = 5.0


class _ProcessTableBatch:
    def __init__(self) -> None:
        self.listings: dict[tuple[str, ...], list[list[str]] | None] = {}
        self.sids: dict[int, int | None] = {}


_BATCH_PS_CACHE: ContextVar[_ProcessTableBatch | None] = ContextVar(
    "_BATCH_PS_CACHE", default=None
)


@contextmanager
def batch_process_table() -> Iterator[None]:
    """Cache `ps -A` listings and `os.getsid` lookups across `group_rows` calls."""
    token = _BATCH_PS_CACHE.set(_ProcessTableBatch())
    try:
        yield
    finally:
        _BATCH_PS_CACHE.reset(token)


def _list_all_rows(
    columns: tuple[str, ...],
    timeout: float,
) -> list[list[str]] | None:
    command = ["ps", "-A", "-o", "pid=", "-o", "pgid="]
    for column in columns:
        command += ["-o", column]
    try:
        result = run_ps(command, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return [fields for line in result.stdout.splitlines() if (fields := line.split())]


def group_rows(
    process_group_id: int,
    columns: tuple[str, ...] = (),
    *,
    timeout: float = LISTING_TIMEOUT_SECONDS,
) -> list[list[str]] | None:
    """`pid pgid <columns>` for each member of the group.

    None when ps is unavailable, fails, or times out.

    `ps -g` selects by process group on macOS but by session on Linux, so every
    process is listed and filtered here.
    """
    batch = _BATCH_PS_CACHE.get()
    if batch is None:
        all_rows = _list_all_rows(columns, timeout)
    elif columns in batch.listings:
        all_rows = batch.listings[columns]
    else:
        all_rows = _list_all_rows(columns, timeout)
        batch.listings[columns] = all_rows
    if all_rows is None:
        return None
    sids = None if batch is None else batch.sids
    return [
        fields
        for fields in all_rows
        if _is_member(int(fields[0]), int(fields[1]), process_group_id, sids=sids)
    ]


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


def live_members(
    process_group_id: int, timeout: float = LISTING_TIMEOUT_SECONDS
) -> tuple[int, ...] | None:
    """The members that have not exited. None when ps could not list them."""
    rows = group_rows(process_group_id, ("stat=",), timeout=timeout)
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


# <sys/proc_info.h>: the short record of a process, which an exited one no longer has.
_PROC_PIDT_SHORTBSDINFO = 13
_SHORT_RECORD_SIZE = 64


_darwin_libc: list[Any] = []


def _darwin_library(cache: list[Any] = _darwin_libc) -> Any:
    """The C library, loaded once: a zombie poll asks many times."""
    import ctypes

    if not cache:
        cache.append(ctypes.CDLL(None, use_errno=True))
    return cache[0]


def _darwin_is_zombie(pid: int, *, library: Callable[[], Any] = _darwin_library) -> bool:
    import ctypes

    libc = library()
    record = ctypes.create_string_buffer(_SHORT_RECORD_SIZE)
    ctypes.set_errno(0)
    filled = libc.proc_pidinfo(
        ctypes.c_int(pid),
        ctypes.c_int(_PROC_PIDT_SHORTBSDINFO),
        ctypes.c_uint64(0),
        record,
        ctypes.c_int(_SHORT_RECORD_SIZE),
    )
    # XNU keeps no short record for an exited process: a number that still
    # answers signal 0 but has none names a zombie.
    return filled != _SHORT_RECORD_SIZE and ctypes.get_errno() == errno.ESRCH


def _is_zombie(
    pid: int,
    platform: str = sys.platform,
    *,
    darwin: Callable[[int], bool] = _darwin_is_zombie,
) -> bool:
    """Whether the process holding this number has exited and is not yet collected."""
    if platform == "darwin":
        return darwin(pid)
    try:
        with open(f"/proc/{pid}/stat", "rb") as record:
            stat = record.read()
    except OSError:
        return False
    # The state follows the command name, which may itself hold ')'.
    return stat.rpartition(b")")[2].split()[:1] == [b"Z"]


class ProcessHandle:
    """A hold on one process, so a signal cannot reach whoever reuses its number.

    On Linux a pidfd names the process it was opened on for as long as it is
    open. Where there is no pidfd the number itself is all there is, and the
    window between the last read of it and the signal stays open.
    """

    def __init__(self, pid: int, descriptor: int | None, *, gone: bool = False) -> None:
        self.pid = pid
        self.descriptor = descriptor
        self.gone = gone

    def send(self, sig: int) -> bool:
        """True when the signal was delivered or the process has gone."""
        try:
            if self.descriptor is not None:
                signal.pidfd_send_signal(self.descriptor, sig)
            else:
                os.kill(self.pid, sig)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return True

    def has_ended(self) -> bool:
        """True once the process has exited, whether or not it is collected."""
        if self.descriptor is not None:
            # A pidfd reads ready once its process exits, before it is collected.
            poller = select.poll()
            # A pidfd reports only that it can be read, once its process exits.
            poller.register(self.descriptor)
            return bool(poller.poll(0))
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return _is_zombie(self.pid)

    def close(self) -> None:
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None


def open_process_handle(
    pid: int,
    *,
    pidfd_open: Callable[[int], int] | None = getattr(os, "pidfd_open", None),
) -> ProcessHandle:
    """Hold the process numbered `pid`. Raises OSError when no hold can be had.

    Only a kernel without pidfd (before 5.3) falls back to the number; a pidfd
    refused for any other reason, a descriptor limit say, is not replaced by it.
    """
    if pid <= 0:
        raise ValueError(f"{pid} names a set of processes, not one")
    if pidfd_open is not None:
        try:
            return ProcessHandle(pid, pidfd_open(pid))
        except ProcessLookupError:
            return ProcessHandle(pid, None, gone=True)
        except OSError as error:
            if error.errno != errno.ENOSYS:
                raise
    # Without a pidfd only the number is held: it is free now or it is not.
    handle = ProcessHandle(pid, None)
    handle.gone = handle.has_ended()
    return handle


def signal_if_proven(
    pid: int,
    sig: signal.Signals,
    proven: Callable[[], bool | None],
    *,
    wait_seconds: float = 0.5,
    open_handle: Callable[[int], ProcessHandle] = open_process_handle,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Signal `pid` once `proven` answers True for it. True when it has ended.

    The process is held from before the proof is read until the signal, so a
    number reused after the read names a process the signal does not reach. An
    answer of None is a read taken mid-exec and is asked again until the wait
    runs out; False is final. A process that ends meanwhile counts as ended.
    """
    try:
        handle = open_handle(pid)
    except (OSError, ValueError):
        return False
    if handle.gone:
        return True
    try:
        deadline = clock() + wait_seconds
        while True:
            answer = proven()
            if answer is True:
                return handle.send(sig)
            if answer is False:
                return False
            if handle.has_ended():
                return True
            if clock() >= deadline:
                return False
            sleep(0.01)
    finally:
        handle.close()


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


def _is_member(
    pid: int,
    listed_group: int,
    process_group_id: int,
    *,
    sids: dict[int, int | None] | None = None,
) -> bool:
    """True for the group, and for the session an upstream leads.

    A descendant can take a group of its own and stay in that session.
    """
    if listed_group == process_group_id:
        return True
    if sids is not None and pid in sids:
        return sids[pid] == process_group_id
    try:
        sid: int | None = os.getsid(pid)
    except OSError:
        sid = None
    if sids is not None:
        sids[pid] = sid
    return sid == process_group_id
