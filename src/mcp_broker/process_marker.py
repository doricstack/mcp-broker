"""The mark an upstream's processes carry, so a later broker can know them.

A pid says nothing about who holds it once the kernel has issued it again. Each
start of an upstream puts a fresh value in its environment, which descendants
inherit, and records it. Linux shows a process's start environment under /proc;
macOS returns it through sysctl, except for Apple platform binaries.
"""

from __future__ import annotations

import ctypes
import os
import sys
import uuid
from pathlib import Path
from typing import Callable


MARKER_VARIABLE = "MCP_BROKER_UPSTREAM_MARKER"

# <sys/sysctl.h>: the strings a process was started with, and their size limit.
_CTL_KERN = 1
_KERN_ARGMAX = 8
_KERN_PROCARGS2 = 49

# The room a first read of an environment is given: no less than the limit
# Linux had before it tied the limit to the stack, and no more than a buffer
# can sensibly be, which an unlimited stack's reported limit is not.
_LEAST_ROOM = 131_072
_MOST_ROOM = 8_388_608
# How many times macOS is asked, for two answers in a row that agree.
_DARWIN_READS = 4


def new_marker() -> str:
    return uuid.uuid4().hex


def carries_marker(pid: int, marker: str) -> bool:
    """Whether the process was started with this mark.

    False when its environment cannot be read, which proves nothing either way.
    """
    return shows_marker(pid, marker) is True


def shows_marker(pid: int, marker: str) -> bool | None:
    """Whether the whole environment the process shows holds this mark.

    None when it shows none: a process in the middle of exec, one that has
    exited or belongs to another user, or a host that will not show it.
    """
    return _shows_in(_start_environment(pid), marker)


def _shows_in(environment: list[bytes], marker: str) -> bool | None:
    if environment in ([], [b""]):
        return None
    if f"{MARKER_VARIABLE}={marker}".encode() in environment:
        return True
    # Bash writes a NUL over each `=` for a moment while it imports its
    # environment, so a field without one is a read taken in that moment and
    # not the whole of the environment.
    if any(field and b"=" not in field for field in environment):
        return None
    return False


def _start_environment(pid: int, platform: str = sys.platform) -> list[bytes]:
    """Empty when the host will not show it."""
    return _ENVIRONMENT_READERS.get(platform, _unreadable_environment)(pid)


def _unreadable_environment(_pid: int) -> list[bytes]:
    return []


def _linux_start_environment(pid: int, proc_root: Path = Path("/proc")) -> list[bytes]:
    try:
        data = _read_in_one_call(proc_root / str(pid) / "environ")
    except OSError:
        return []
    fields = data.split(b"\0")
    # A read cut short during exec can end inside an environment field.
    return fields if data.endswith(b"\0") else fields[:-1]


def _read_in_one_call(
    path: Path,
    room: int | None = None,
    *,
    read: Callable[[int, int], bytes] = os.read,
) -> bytes:
    """All of a /proc file, from a single read() of it.

    The kernel holds the process's memory still for one read() and no longer. A
    reader that grows its buffer over several calls gets the start of the
    environment, then nothing once the process has replaced its program, and
    returns the part as if it were the whole. One call with room for all of it
    returns the whole or nothing.
    """
    room = _first_room(_argument_limit()) if room is None else room
    while True:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            data = read(descriptor, room)
        finally:
            os.close(descriptor)
        # A read that filled its room may have left some behind.
        if len(data) < room:
            return data
        room *= 2


def _first_room(limit: int) -> int:
    return min(max(limit, _LEAST_ROOM), _MOST_ROOM)


def _argument_limit(name: str = "SC_ARG_MAX") -> int:
    """The most bytes of arguments and environment this host starts a process with."""
    try:
        return os.sysconf(name)
    except (ValueError, OSError):
        return -1


def _darwin_environment_once(pid: int) -> list[bytes]:
    libc = ctypes.CDLL(None)
    limit = ctypes.c_int(0)
    size = ctypes.c_size_t(ctypes.sizeof(limit))
    if _sysctl(libc, (_CTL_KERN, _KERN_ARGMAX), ctypes.byref(limit), size):
        return []
    strings = ctypes.create_string_buffer(limit.value)
    size = ctypes.c_size_t(limit.value)
    if _sysctl(libc, (_CTL_KERN, _KERN_PROCARGS2, pid), strings, size):
        return []
    return _procargs_environment(strings.raw[: size.value])


def _procargs_environment(data: bytes) -> list[bytes]:
    count_size = ctypes.sizeof(ctypes.c_int)
    if not data.endswith(b"\0"):
        return []
    # Read unsigned: a negative argc becomes a count no answer holds, and is
    # refused below with any other. An answer too short for one has no path.
    count = int.from_bytes(data[:count_size], sys.byteorder)
    path, _, rest = data[count_size:].partition(b"\0")
    # XNU rounds the executable path, including its terminator, to a pointer boundary.
    alignment = ctypes.sizeof(ctypes.c_void_p)
    padding = (-(len(path) + 1)) % alignment
    if count <= 0 or not path or rest[:padding] != b"\0" * padding:
        return []
    fields = rest[padding:].split(b"\0")[:-1]
    argv = fields[:count]
    marker_prefix = MARKER_VARIABLE.encode() + b"="
    if len(argv) != count or any(not arg or arg.startswith(marker_prefix) for arg in argv):
        return []
    environment = []
    for field in fields[count:]:
        if not field:
            # XNU pads the end of argv and envv to a pointer boundary when it is
            # not on one. Without padding, applev's KEY=VALUE strings follow
            # straight on and are returned with the environment; none carries
            # a mark.
            break
        key, separator, _ = field.partition(b"=")
        if not key or not separator:
            return []  # A rewritten argv can leave an argument past argc.
        environment.append(field)
    return environment


def _darwin_start_environment(
    pid: int, *, read: Callable[[int], list[bytes]] = _darwin_environment_once
) -> list[bytes]:
    """Empty unless the kernel gave the same answer twice in a row.

    XNU copies the strings without holding the process still, so an answer taken
    across an execve can mix two programs. A mixed answer is never matched
    against a mark: only one that a second read repeated is returned.
    """
    previous = read(pid)
    for _ in range(_DARWIN_READS - 1):
        current = read(pid)
        if current == previous:
            return current
        previous = current
    return []


def _sysctl(
    libc: ctypes.CDLL,
    name: tuple[int, ...],
    into: object,
    size: ctypes.c_size_t,
) -> int:
    """Read one kernel value into the buffer; non-zero when the kernel refuses."""
    return int(
        libc.sysctl(
            (ctypes.c_int * len(name))(*name),
            ctypes.c_uint(len(name)),
            into,
            ctypes.byref(size),
            None,
            ctypes.c_size_t(0),
        )
    )


_ENVIRONMENT_READERS = {
    "darwin": _darwin_start_environment,
    "linux": _linux_start_environment,
}
