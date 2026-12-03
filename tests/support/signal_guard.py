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
import errno
import os
import signal
import struct
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable


_PROC = Path("/proc")
_DARWIN = sys.platform == "darwin"
_MARKER_NAME = "MCP_BROKER_TEST_RUN"
# The variable a test gives a child it builds an environment for by hand.
MARKER_NAME = _MARKER_NAME
_CHILD_GUARD = Path(__file__).resolve().parent / "child_guard"
# Above every kernel's pid limit, so nobody can hold such a number.
_NEVER_ISSUED = 400_000_000
# How long a live process may stay unreadable and still be one in exec.
_EXEC_WAIT_SECONDS = 0.5
# The room a first read of an environment is given, whatever the host reports.
_LEAST_ROOM = 131_072
_MOST_ROOM = 8_388_608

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
# The kernel's pidfd_send_signal, kept once: the guard stands in front of it.
_pidfd_sender: list[Callable[..., None]] = _kept.setdefault("pidfd_sender", [])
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
    _guard_pidfd_signals()


def _guard_pidfd_signals() -> None:
    """Judge pidfd signals as os.kill ones: CPython raises no audit event for them.

    The target is the process the kernel says the descriptor names, whatever
    number the caller carries beside it.
    """
    sender = getattr(signal, "pidfd_send_signal", None)
    if sender is None or _pidfd_sender:
        return
    _pidfd_sender.append(sender)
    signal.pidfd_send_signal = _guarded_pidfd_send_signal  # type: ignore[assignment]


# <linux/pidfd.h>: signal a whole process group (Linux 6.9). The kernel signals
# the group numbered like the target, not the group the target is in now.
_PIDFD_SIGNAL_PROCESS_GROUP = 4


def _guarded_pidfd_send_signal(
    pidfd: int, sig: int, siginfo: None = None, flags: int = 0
) -> None:
    target = _pidfd_target(pidfd, sig)
    if flags & _PIDFD_SIGNAL_PROCESS_GROUP and abs(target) < _NEVER_ISSUED:
        _audit("os.killpg", (target, sig))
    else:
        _audit("os.kill", (target, sig))
    _pidfd_sender[0](pidfd, sig, siginfo, flags)


def _pidfd_target(pidfd: int, sig: int, *, proc: Path = _PROC) -> int:
    """The process the kernel says this pidfd names.

    A descriptor that is not a pidfd fails as the kernel fails it. One whose
    process the guard cannot see, in a namespace this one cannot, is refused.
    """
    try:
        link = os.readlink(proc / "self" / "fd" / str(pidfd))
        info = (proc / "self" / "fdinfo" / str(pidfd)).read_text()
    except OSError as error:
        raise OSError(errno.EBADF, os.strerror(errno.EBADF)) from error
    if not (link == "anon_inode:[pidfd]" or link.startswith("pidfd:")):
        raise OSError(errno.EBADF, os.strerror(errno.EBADF))
    for line in info.splitlines():
        name, _, value = line.partition(":")
        if name != "Pid":
            continue
        pid = int(value)
        if pid == -1:
            # The process has exited and been collected.
            raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
        if pid > 0:
            return pid
        break
    if sig == 0:
        # Signal 0 delivers nothing; a number nobody holds is passed.
        return _NEVER_ISSUED
    _refusals.append((-pidfd, sig))
    raise ForeignSignalRefused(f"descriptor {pidfd} names no process the guard can see")


def _guard_the_interpreters_started_here() -> None:
    entries = [entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep) if entry]
    if str(_CHILD_GUARD) not in entries:
        os.environ["PYTHONPATH"] = child_pythonpath(*entries)


def _audit(event: str, args: tuple[object, ...]) -> None:
    _judge(event, args)


def _judge(
    event: str,
    args: tuple[object, ...],
    *,
    members: Callable[[int], list[int] | None] | None = None,
    belongs: Callable[[int], bool | None] | None = None,
) -> None:
    """Let the signal through, or raise: ESRCH when it reaches nobody, else a refusal.

    The first audit hook to raise stops every later one from seeing the call,
    so a signal that harms nothing is let through.
    """
    if event not in ("os.kill", "os.killpg"):
        return
    if members is None:
        members = _group_members
    if belongs is None:
        belongs = _belongs_to_the_run
    target, sig = int(str(args[0])), int(str(args[1]))
    # Signal 0 delivers nothing.
    if sig == 0 or abs(target) >= _NEVER_ISSUED:
        return
    # Zero and -1 name whole sets: the caller's group, or everything it may signal.
    names_a_set = target in (0, -1) or (event == "os.killpg" and target < 0)
    if event == "os.kill" and target > 0:
        reached: list[int] | None = [target]
    else:
        reached = members(abs(target))
        if reached == [] and _is_uncollected(abs(target)):
            # XNU lists no member that has exited, but a leader not yet
            # collected holds the group's number.
            reached = [abs(target)]
    if reached is not None and not names_a_set:
        owned = []
        for pid in reached:
            answer = belongs(pid)
            if answer is None and _is_uncollected(pid):
                # Exited, its number still held: the signal reaches nothing.
                answer = True
            owned.append(answer)
        if all(answer is None for answer in owned):
            # Stop the syscall here. The target number may already have been reissued.
            raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
        if False not in owned:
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


def _belongs_to_the_run(pid: int) -> bool | None:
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


def _inherited_the_marker(pid: int) -> bool | None:
    if _DARWIN:
        return _darwin_inherited_the_marker(pid)
    return _linux_inherited_the_marker(pid)


def _linux_inherited_the_marker(
    pid: int,
    *,
    read: Callable[[Path], bytes] | None = None,
    has_exited: Callable[[int], bool] | None = None,
) -> bool | None:
    if read is None:
        read = _read_in_one_call
    if has_exited is None:
        has_exited = _linux_has_exited
    deadline = time.monotonic() + _EXEC_WAIT_SECONDS
    while True:
        try:
            environ = read(_PROC / str(pid) / "environ")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            # Gone, exiting, hidden or another user's: look for evidence of exit.
            environ = b""
        except OSError:
            return False
        fields = environ.split(b"\0")[:-1]
        if _installed[0] in fields:
            return True
        if has_exited(pid):
            return None
        # A live process shows none while it is in the middle of exec, and bash
        # writes a NUL over each `=` for a moment while it imports its
        # environment, so either is asked again until the wait runs out.
        # Anything else is the whole of its environment and is final: see
        # `_read_in_one_call`.
        in_flux = not environ or any(field and b"=" not in field for field in fields)
        if not in_flux or time.monotonic() >= deadline:
            return False
        time.sleep(0.001)


def _read_in_one_call(path: Path, room: int | None = None) -> bytes:
    """All of a /proc file, from a single read() of it.

    The kernel holds the process's memory still for one read() and no longer.
    `Path.read_bytes` grows its buffer over several calls, the first two ending
    at 8192 and 16640 bytes: when the process replaces its program between two
    of them, the next call returns nothing and the part already read comes back
    as if it were the whole. One call with room for all of it returns the whole
    or nothing. A read that fills its room is asked again with twice as much.

    The same function as `mcp_broker.process_marker._read_in_one_call`, kept as
    a copy: this module is loaded into every interpreter a run starts, whether
    or not the broker can be imported there, and a mutation run rewrites the
    broker's copy while this one has to keep judging its signals.
    """
    if room is None:
        try:
            limit = os.sysconf("SC_ARG_MAX")
        except (ValueError, OSError):
            limit = -1
        # An unlimited stack reports a limit no buffer can be given.
        room = min(max(limit, _LEAST_ROOM), _MOST_ROOM)
    while True:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            data = os.read(descriptor, room)
        finally:
            os.close(descriptor)
        if len(data) < room:
            return data
        room *= 2


def _is_uncollected(pid: int) -> bool:
    """Exited, and nobody has taken its exit status: its number cannot be reissued."""
    if not _DARWIN:
        return _stat_fields(pid)[:1] == ["Z"]
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    # XNU keeps no record readable for an exited process it still holds.
    try:
        _darwin_parent(pid)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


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


def _darwin_parent(pid: int, *, libc: Any = None) -> int:
    """Raises ProcessLookupError once the process has exited, collected or not."""
    if libc is None:
        libc = _libc[0]
    record = ctypes.create_string_buffer(_SHORT_RECORD_SIZE)
    # Only this call's failure may be read back: errno is not cleared on success.
    ctypes.set_errno(0)
    filled = libc.proc_pidinfo(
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


def _darwin_start_strings(pid: int) -> list[bytes] | None:
    """The environment a process of this user was started with."""
    limit = ctypes.c_int(0)
    if _sysctl((_CTL_KERN, _KERN_ARGMAX), limit, ctypes.sizeof(limit)) is None:
        return None
    strings = ctypes.create_string_buffer(limit.value)
    filled = _sysctl((_CTL_KERN, _KERN_PROCARGS2, pid), strings, limit.value)
    if filled is None:
        return None
    return _procargs_environment(strings.raw[:filled])


def _procargs_environment(data: bytes) -> list[bytes]:
    count_size = ctypes.sizeof(ctypes.c_int)
    if len(data) < count_size or not data.endswith(b"\0"):
        return []
    count = int.from_bytes(data[:count_size], sys.byteorder, signed=True)
    path, _, rest = data[count_size:].partition(b"\0")
    # XNU rounds the executable path, including its terminator, to a pointer boundary.
    alignment = ctypes.sizeof(ctypes.c_void_p)
    padding = (-(len(path) + 1)) % alignment
    if count <= 0 or not path or rest[:padding] != b"\0" * padding:
        return []
    fields = rest[padding:].split(b"\0")[:-1]
    argv = fields[:count]
    marker_prefix = _MARKER_NAME.encode() + b"="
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


def _darwin_inherited_the_marker(
    pid: int,
    *,
    read: Callable[[int], list[bytes] | None] = _darwin_start_strings,
    clock: Callable[[], float] = time.monotonic,
    parent: Callable[[int], int] | None = None,
) -> bool | None:
    if parent is None:
        parent = _darwin_parent
    deadline = clock() + _EXEC_WAIT_SECONDS
    previous: list[bytes] | None = None
    started_with = read(pid)
    while True:
        # An empty answer is one XNU gave in a form that does not parse: as
        # unreadable as no answer, so it proves nothing however often it repeats.
        if started_with:
            # XNU copies the strings without holding the process still, so an
            # answer taken across an execve can be stale or cut short. A second
            # read must repeat the whole answer before it can prove ownership.
            if started_with == previous:
                return _installed[0] in started_with
            if previous is None:
                # The first readable answer is confirmed even if it used up the
                # wait, so a slow read cannot turn into a refusal on its own.
                previous = started_with
                started_with = read(pid)
                continue
        else:
            # Unreadable: a process that has exited, one in exec, or another user's.
            try:
                parent(pid)
            except ProcessLookupError:
                return None
            except OSError:
                return False
        if clock() >= deadline:
            return False
        previous = started_with or None
        time.sleep(0.001)
        started_with = read(pid)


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
