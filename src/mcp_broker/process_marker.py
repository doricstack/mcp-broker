"""The mark an upstream's processes carry, so a later broker can know them.

A pid says nothing about who holds it once the kernel has issued it again. Each
start of an upstream puts a fresh value in its environment, which descendants
inherit, and records it. Linux shows a process's start environment under /proc;
macOS returns it through sysctl, except for Apple platform binaries.
"""

from __future__ import annotations

import ctypes
import sys
import uuid
from pathlib import Path


MARKER_VARIABLE = "MCP_BROKER_UPSTREAM_MARKER"

# <sys/sysctl.h>: the strings a process was started with, and their size limit.
_CTL_KERN = 1
_KERN_ARGMAX = 8
_KERN_PROCARGS2 = 49


def new_marker() -> str:
    return uuid.uuid4().hex


def carries_marker(pid: int, marker: str) -> bool:
    """Whether the process was started with this mark.

    False when its environment cannot be read, which proves nothing either way.
    """
    return f"{MARKER_VARIABLE}={marker}".encode() in _start_environment(pid)


def _start_environment(pid: int, platform: str = sys.platform) -> list[bytes]:
    """Empty when the host will not show it."""
    return _ENVIRONMENT_READERS.get(platform, _unreadable_environment)(pid)


def _unreadable_environment(_pid: int) -> list[bytes]:
    return []


def _linux_start_environment(pid: int, proc_root: Path = Path("/proc")) -> list[bytes]:
    try:
        return (proc_root / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        return []


def _darwin_start_environment(pid: int) -> list[bytes]:
    libc = ctypes.CDLL(None)
    limit = ctypes.c_int(0)
    size = ctypes.c_size_t(ctypes.sizeof(limit))
    if _sysctl(libc, (_CTL_KERN, _KERN_ARGMAX), ctypes.byref(limit), size):
        return []
    strings = ctypes.create_string_buffer(limit.value)
    size = ctypes.c_size_t(limit.value)
    if _sysctl(libc, (_CTL_KERN, _KERN_PROCARGS2, pid), strings, size):
        return []
    # The argument count, the program's path, padding, the arguments, then the
    # environment.
    data = strings.raw[: size.value]
    count = int.from_bytes(data[: ctypes.sizeof(ctypes.c_int)], sys.byteorder)
    _, _, rest = data[ctypes.sizeof(ctypes.c_int) :].partition(b"\0")
    return rest.lstrip(b"\0").split(b"\0")[count:]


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
