"""Refuse a signal to a process this test run did not start.

A test that invents a pid or group number reaches whoever holds it: the broker's
stop and reap paths send real signals to the members they list from the host.

A process belongs to the run when an ancestor carries the run's pid or it
inherited the run's marker. Ownership is read from /proc on Linux and from the
kernel's process records on macOS; a host with neither is not guarded.

The interpreters a run starts are guarded through `child_guard/sitecustomize.py`
on their PYTHONPATH. One given a PYTHONPATH of its own needs `child_pythonpath`.
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
import time
import uuid
from pathlib import Path
from typing import Any


_PROC = Path("/proc")
_DARWIN = sys.platform == "darwin"
_MARKER_NAME = "MCP_BROKER_TEST_RUN"
_CHILD_GUARD = Path(__file__).resolve().parent / "child_guard"
# Above every kernel's pid limit, so nobody can hold such a number.
_NEVER_ISSUED = 400_000_000
# How long a live process may stay unreadable and still be one in exec.
_EXEC_WAIT_SECONDS = 0.5

# <sys/proc_info.h>: the record any user may read about any process, and its size.
_PROC_PIDT_SHORTBSDINFO = 13
_SHORT_RECORD_SIZE = 64
# <sys/sysctl.h>: the strings a process was started with, and their size limit.
_CTL_KERN = 1
_KERN_ARGMAX = 8
_KERN_PROCARGS2 = 49


class ForeignSignalRefused(BaseException):
    """Not an OSError: the code under test swallows those around its signals."""


# Kept on `sys`, so it outlives a reload of this module: an audit hook cannot be
# removed, and a second one would not know what the first was told.
_kept: dict[str, Any] = sys.__dict__.setdefault(
    "_mcp_broker_signal_guard",
    {
        "refused": ForeignSignalRefused,
        "refusals": [],
        "installed": [],
        "libc": [],
        "own_run": [],
    },
)
ForeignSignalRefused = _kept["refused"]
_refusals: list[tuple[int, int]] = _kept["refusals"]
_installed: list[bytes] = _kept["installed"]
_libc: list[ctypes.CDLL] = _kept["libc"]
# Set once this interpreter has decided it is a run of its own.
_own_run: list[str] = _kept["own_run"]


def take_refusals() -> list[tuple[int, int]]:
    """Return what has been refused since the last call, and forget it."""
    taken = list(_refusals)
    _refusals.clear()
    return taken


def child_pythonpath(*entries: str | Path) -> str:
    """A PYTHONPATH that keeps the guard in an interpreter given these entries."""
    return os.pathsep.join([str(_CHILD_GUARD), *map(str, entries)])


def install(*, started_by_the_run: bool = False) -> None:
    """Start guarding this interpreter.

    A test run takes a marker of its own: an inherited one may belong to an
    earlier run whose processes are still alive. Its xdist workers and the
    interpreters it starts keep the one they inherit.
    """
    if not (_DARWIN or (_PROC / "self" / "stat").exists()):
        return
    keeps = started_by_the_run or "PYTEST_XDIST_WORKER" in os.environ
    if not keeps and not _own_run:
        _own_run.append(uuid.uuid4().hex)
        os.environ[_MARKER_NAME] = _own_run[0]
    run = os.environ.setdefault(_MARKER_NAME, uuid.uuid4().hex)
    _guard_the_interpreters_started_here()
    if _installed:
        _installed[0] = f"{_MARKER_NAME}={run}".encode()
        return
    if _DARWIN:
        _libc.append(ctypes.CDLL(None, use_errno=True))
    _installed.append(f"{_MARKER_NAME}={run}".encode())
    sys.addaudithook(_audit)


def _guard_the_interpreters_started_here() -> None:
    entries = [entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep) if entry]
    if str(_CHILD_GUARD) not in entries:
        os.environ["PYTHONPATH"] = child_pythonpath(*entries)


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event not in ("os.kill", "os.killpg"):
        return
    target, sig = int(str(args[0])), int(str(args[1]))
    # Signal 0 delivers nothing.
    if sig == 0 or abs(target) >= _NEVER_ISSUED:
        return
    # Zero and -1 name whole sets: the caller's group, or everything it may signal.
    names_a_set = target in (0, -1) or (event == "os.killpg" and target < 0)
    if event == "os.kill" and target > 0:
        reached: list[int] | None = [target]
    else:
        reached = _group_members(abs(target))
    # A group that could not be listed is not known to be the run's.
    owned = reached is not None and all(_belongs_to_the_run(pid) for pid in reached)
    if owned and not names_a_set:
        return
    _refusals.append((target, sig))
    raise ForeignSignalRefused(
        f"{event}({target}, {sig}) reaches a process this run did not start"
    )


def _group_members(group: int) -> list[int] | None:
    if _DARWIN:
        return _darwin_group_members(group)
    members = []
    for entry in _PROC.iterdir():
        if not entry.name.isdigit():
            continue
        fields = _stat_fields(int(entry.name))
        if fields and int(fields[2]) == group:
            members.append(int(entry.name))
    if members:
        return members
    # Nothing listed: the group is gone, or its records are hidden from this user.
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return []
    except PermissionError:
        pass
    return None


def _stat_fields(pid: int) -> list[str]:
    """State, parent, group and what follows; empty once the process is gone."""
    try:
        stat = (_PROC / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return stat[stat.rindex(")") + 2 :].split()


def _belongs_to_the_run(pid: int) -> bool:
    ancestor = pid
    while ancestor > 1:
        if ancestor == os.getpid():
            return True
        parent = _parent(ancestor)
        if parent is None:
            break
        ancestor = parent
    return _inherited_the_marker(pid)


def _parent(pid: int) -> int | None:
    """None once the process is gone."""
    if _DARWIN:
        try:
            return _darwin_parent(pid)
        except OSError:
            return None
    fields = _stat_fields(pid)
    return int(fields[1]) if fields else None


def _inherited_the_marker(pid: int) -> bool:
    if _DARWIN:
        return _darwin_inherited_the_marker(pid)
    return _linux_inherited_the_marker(pid)


def _linux_inherited_the_marker(pid: int) -> bool:
    deadline = time.monotonic() + _EXEC_WAIT_SECONDS
    while True:
        try:
            environ = (_PROC / str(pid) / "environ").read_bytes()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            # Gone, exiting, hidden or another user's: the checks below tell which.
            environ = b""
        except OSError:
            return False
        if _installed[0] in environ.split(b"\0"):
            return True
        # A process that has exited shows no environment and cannot be harmed.
        if _linux_has_exited(pid):
            return True
        # A live process shows none while it is in the middle of exec.
        if environ or time.monotonic() >= deadline:
            return False
        time.sleep(0.001)


def _linux_has_exited(pid: int) -> bool:
    """A zombie, or gone. A record this user cannot read proves neither."""
    if _stat_fields(pid)[:1] == ["Z"]:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


def _darwin_parent(pid: int) -> int:
    """Raises ProcessLookupError once the process has exited, collected or not."""
    record = ctypes.create_string_buffer(_SHORT_RECORD_SIZE)
    filled = _libc[0].proc_pidinfo(
        ctypes.c_int(pid),
        ctypes.c_int(_PROC_PIDT_SHORTBSDINFO),
        ctypes.c_uint64(0),
        record,
        ctypes.c_int(_SHORT_RECORD_SIZE),
    )
    if filled != _SHORT_RECORD_SIZE:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    # pid, parent, group, status: the record's first four fields.
    return int(struct.unpack_from("4I", record.raw)[1])


def _darwin_group_members(group: int) -> list[int] | None:
    """None when the kernel would not list the group, or the list did not fit."""
    libc = _libc[0]
    # No group holds more processes than the host does.
    room = libc.proc_listallpids(None, ctypes.c_int(0)) + 64
    if room <= 64:
        return None
    pids = (ctypes.c_int * room)()
    count = libc.proc_listpgrppids(ctypes.c_int(group), pids, ctypes.c_int(ctypes.sizeof(pids)))
    # A full buffer may have dropped members.
    if count < 0 or count >= room:
        return None
    return list(pids[:count])


def _darwin_inherited_the_marker(pid: int) -> bool:
    deadline = time.monotonic() + _EXEC_WAIT_SECONDS
    while True:
        started_with = _darwin_start_strings(pid)
        if started_with is not None:
            return _installed[0] in started_with
        # Unreadable: a process that has exited and cannot be harmed, one in the
        # middle of exec, or another user's.
        try:
            _darwin_parent(pid)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.001)


def _darwin_start_strings(pid: int) -> list[bytes] | None:
    """The arguments and environment a process of this user was started with."""
    limit = ctypes.c_int(0)
    if _sysctl((_CTL_KERN, _KERN_ARGMAX), limit, ctypes.sizeof(limit)) is None:
        return None
    strings = ctypes.create_string_buffer(limit.value)
    filled = _sysctl((_CTL_KERN, _KERN_PROCARGS2, pid), strings, limit.value)
    if filled is None:
        return None
    return strings.raw[:filled].split(b"\0")


def _sysctl(
    name: tuple[int, ...],
    into: ctypes.c_int | ctypes.Array[ctypes.c_char],
    room: int,
) -> int | None:
    """Read one kernel value into the buffer; the bytes written, or None on failure."""
    size = ctypes.c_size_t(room)
    failed = _libc[0].sysctl(
        (ctypes.c_int * len(name))(*name),
        ctypes.c_uint(len(name)),
        ctypes.byref(into),
        ctypes.byref(size),
        None,
        ctypes.c_size_t(0),
    )
    return None if failed else int(size.value)
