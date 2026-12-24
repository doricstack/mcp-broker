"""Run the broker daemon in this process, and stop it when its parent dies.

``DaemonProcess`` starts ``python -m mcp_broker.testing.daemon_launcher <fd>
<socket-dir> serve ...``. The process is the daemon itself, the same
``mcp_broker.daemon.main`` that ``python -m mcp_broker.daemon`` runs, with one
thread added: it reads the lifeline, a pipe whose write end only the parent
holds and never writes to. When the parent exits for any reason, SIGKILL
included, the kernel closes that end and the read returns EOF. The daemon is
then asked to stop over its own socket, which stops its upstreams, and the
socket directory the parent made is removed once the daemon has answered and
closed that connection. The order matters: the daemon wakes its own blocked
``accept`` by connecting to its socket path after it answers a stop. A path
removed before then leaves nothing to connect to, and the daemon has to end
that ``accept`` by shutting down and closing the listening socket instead.

POSIX only. The harness hands the lifeline over with ``pass_fds``, talks to the
daemon over ``AF_UNIX``, and the daemon takes its lock with ``fcntl``; none of
those exist on Windows, and the harness tests skip there. A pipe behaves the
same on macOS and Linux. ``prctl(PR_SET_PDEATHSIG)`` is Linux only, and polling
``getppid`` costs a wakeup per interval.

A daemon that cannot be reached when the parent dies (not yet listening, or
frozen past the stop timeout) is ended with ``os._exit``. An upstream it had
already started is then left to the broker's ``RuntimeReaper``, since the
process that would have run it is gone.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
from typing import Callable, Sequence

from mcp_broker.daemon import main as daemon_main
from mcp_broker.testing.real_daemon import (
    SOCKET_MARKER,
    SOCKET_NAME,
    SOCKET_PREFIX,
    _clear_directory,
    _open_parent,
    _read_marker_at,
    directory_identity,
    marker_names_directory,
    marker_names_socket,
)

STOP_REQUEST = b'{"id":"parent-died","method":"broker/stop"}\n'
STOP_TIMEOUT_SECONDS = 10.0
RESPONSE_BYTES = 65536
# A stop acknowledgement is a small JSON object. A replacement listener that
# streams bytes forever must not be buffered while the parent-death stop runs.
MAX_STOP_RESPONSE_BYTES = 65536
PARENT_DIED_EXIT = 70
USAGE = "usage: daemon_launcher LIFELINE_FD SOCKET_DIR DAEMON_ARGS...\n"
OPEN_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)


def watch_lifeline(fd: int, on_eof: Callable[[], None]) -> threading.Thread:
    """Read ``fd`` to EOF on a thread of its own, then call ``on_eof``."""

    def wait() -> None:
        with open(fd, "rb") as lifeline:
            lifeline.read()
        on_eof()

    thread = threading.Thread(target=wait, name="mcp-broker-lifeline", daemon=True)
    thread.start()
    return thread


def is_harness_socket_dir(socket_dir: Path) -> bool:
    """Whether ``socket_dir`` is a directory ``DaemonProcess`` made and owns.

    The prefix, at least one level below the filesystem root, and the marker
    file the harness writes inside it. The prefix and depth alone would also
    pass a user directory that happens to be named ``mb-backup``. A symlink is
    refused at the path itself and at the marker: resolving either points the
    recursive delete at something the harness never made.
    """
    if socket_dir.is_symlink():
        return False
    resolved = socket_dir.resolve()
    marker = resolved / SOCKET_MARKER
    return (resolved.name.startswith(SOCKET_PREFIX) and len(resolved.parts) >= 3
            and marker.is_file() and not marker.is_symlink())


def _refuse_socket_dir(socket_dir: Path) -> None:
    sys.stderr.write(
        "refusing to remove a directory that is not a harness socket dir: "
        f"{socket_dir.resolve()}\n"
    )


def _named_for_a_harness(socket_dir: Path) -> bool:
    """The name and depth a harness socket directory has.

    The marker read through the descriptor is what proves ownership. This is
    the second condition the launcher has always applied: a directory that is
    not named for the harness, or sits at the filesystem root, is refused even
    if a marker were planted in it.
    """
    resolved = socket_dir.resolve()
    return resolved.name.startswith(SOCKET_PREFIX) and len(resolved.parts) >= 3


def _remove_socket_dir(socket_dir: Path) -> None:
    """Remove a harness socket directory, and refuse anything else.

    The directory is opened through its parent and proved by the marker read
    through that same descriptor; the contents are cleared through it too. The
    name and depth the launcher validates at startup are checked once more,
    after that proof, so the refusal never rests on a path a second process
    could swap between the check and the open. A symlink, a directory that is
    gone, a plain file and a directory carrying someone else's marker are each
    refused here rather than deleted.
    """
    parent_fd = _open_parent(socket_dir)
    if parent_fd is None:
        return
    try:
        try:
            directory_fd = os.open(
                socket_dir.name,
                OPEN_DIR_FLAGS,
                dir_fd=parent_fd,
            )
        except FileNotFoundError:
            # Gone before it could be opened: the removal has its outcome.
            return
        except OSError:
            _refuse_socket_dir(socket_dir)
            return
        try:
            info = os.fstat(directory_fd)
            marker = _read_marker_at(directory_fd)
            if (
                marker is None
                or marker.get("daemon_pid") != os.getpid()
                or not marker_names_directory(
                    marker, (info.st_dev, info.st_ino), socket_dir
                )
                or not _named_for_a_harness(socket_dir)
            ):
                _refuse_socket_dir(socket_dir)
                return
            _clear_directory(directory_fd)
        finally:
            os.close(directory_fd)
        os.rmdir(socket_dir.name, dir_fd=parent_fd)
    except OSError as exc:
        sys.stderr.write(
            f"the harness socket directory could not be removed: {exc}\n"
        )
    finally:
        os.close(parent_fd)


def _stopped(answer: bytes) -> bool:
    """Whether the reply is the daemon's own acknowledgement of the stop.

    A listener that replaced this daemon's socket can answer with an error or
    with a result of its own; only the stop's own ``stopping`` result proves
    the daemon ended. Any other answer leaves the fallback exit to run.
    """
    try:
        payload = json.loads(answer.decode())
    except (UnicodeDecodeError, ValueError, RecursionError):
        # A reply nested deeply enough to exhaust the decoder is not a JSON
        # object this launcher can trust, and must not end the lifeline thread.
        return False
    if not isinstance(payload, dict):
        return False
    result = payload.get("result")
    return isinstance(result, dict) and result.get("stopping") is True


def _wait_until_done(daemon_done: threading.Event | None, deadline: float) -> None:
    """Wait for the daemon's main to return, so its cleanup has finished.

    The daemon unlinks its socket after it answers the stop, and may rename it
    there first, so those entries land in the directory this stop clears. Its
    main returns only after that cleanup, so waiting for it leaves the marker
    alone to remove. A daemon that never returns is waited on only until the
    stop's own deadline.
    """
    if daemon_done is None:
        return
    daemon_done.wait(max(0.0, deadline - time.monotonic()))


def _time_left(deadline: float, *, now: float | None = None) -> float:
    """Seconds until ``deadline`` on the monotonic clock; past it, a timeout.

    A zero timeout would make the socket non-blocking rather than expired, so
    a deadline already reached raises instead of returning one.
    """
    left = deadline - (time.monotonic() if now is None else now)
    if left <= 0:
        raise TimeoutError("the parent-death stop ran past its deadline")
    return left


def _owns_socket(socket_dir: Path) -> bool:
    """Whether the file at ``socket_dir`` is the socket this daemon bound.

    The marker names the daemon's own pid and the socket file's device, inode
    and modification time. A listener that replaced the path after the bind is
    a different file, and its modification time tells it apart from the bound
    one only where the kernel records them finely enough for a rebind to land
    in a later tick (Linux 6.13 and later); on a coarse clock a rebind within
    the same tick matches all three. The open TODO row records the limit and
    the O_PATH-based alternative. A marker written by another harness names a
    different directory.
    """
    try:
        directory_fd = os.open(socket_dir, OPEN_DIR_FLAGS)
    except OSError:
        return False
    try:
        marker = _read_marker_at(directory_fd)
    finally:
        os.close(directory_fd)
    if marker is None:
        return False
    if marker.get("daemon_pid") != os.getpid():
        return False
    if not marker_names_directory(
        marker, directory_identity(socket_dir), socket_dir
    ):
        return False
    return marker_names_socket(marker, socket_dir / SOCKET_NAME)


def _send_stop(socket_dir: Path, deadline: float) -> bool:
    if not _owns_socket(socket_dir):
        return False
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(_time_left(deadline))
            connection.connect(str(socket_dir / SOCKET_NAME))
            connection.sendall(STOP_REQUEST)
            answer = b""
            while True:
                connection.settimeout(_time_left(deadline))
                chunk = connection.recv(RESPONSE_BYTES)
                if not chunk:
                    return _stopped(answer)
                answer += chunk
                if len(answer) > MAX_STOP_RESPONSE_BYTES:
                    # Not the daemon's small acknowledgement. Stop reading
                    # and leave the fallback exit to run.
                    return False
    except OSError:
        return False


def on_parent_death(
    socket_dir: Path,
    *,
    timeout_seconds: float = STOP_TIMEOUT_SECONDS,
    exit_process: Callable[[int], object],
    daemon_done: threading.Event | None = None,
) -> None:
    """Stop the daemon listening in ``socket_dir``, then remove the directory.

    The stop is sent and its connection read to EOF first. The daemon closes
    that connection only after it has woken its own ``accept`` through the
    socket path, so the path has to exist until then. ``timeout_seconds``
    bounds the whole stop, connect, send and every read together, so a daemon
    that keeps trickling bytes cannot hold it open past that.

    The marker is read before anything is sent: only the socket this daemon
    bound, named by its pid, device, inode and modification time, is stopped. A
    listener that replaced the path is not ours to stop, and its
    acknowledgement must not suppress the fallback exit.

    The directory is removed only once ``daemon_done`` is set, so the daemon
    has finished its own cleanup: that cleanup unlinks the socket, and may
    rename it first, into the same directory this removal clears.

    ``exit_process`` is how a daemon that cannot be reached is ended; a test
    passes its own, since the default ends the process that calls it. When
    ``daemon_done`` is set the daemon's main has already returned or raised,
    so an unreachable socket means it stopped, and its own exit stands.
    """
    deadline = time.monotonic() + timeout_seconds
    # The daemon answers the stop before it closes the connection, so an answer
    # is the proof it stopped. An EOF with no answer is not: the daemon's own
    # handler can close the connection on an error, and treating that as a stop
    # would leave it waiting on a socket directory this function then removes.
    answered = _send_stop(socket_dir, deadline)
    # Only a stop this launcher sent and the daemon acknowledged makes its main
    # return and its cleanup run. With no acknowledgement nothing asked the
    # daemon to finish, so waiting for it would keep it serving, and starting
    # upstreams, for the whole stop timeout before the fallback exit.
    if answered:
        _wait_until_done(daemon_done, deadline)
    _remove_socket_dir(socket_dir)
    if (daemon_done is None and not answered) or (
        daemon_done is not None and not daemon_done.is_set()
    ):
        exit_process(PARENT_DIED_EXIT)


def main(
    argv: Sequence[str] | None = None,
    *,
    exit_process: Callable[[int], object] = os._exit,
) -> int:
    """Run the daemon's main with the daemon arguments, watching the lifeline."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        sys.stderr.write(USAGE)
        return 2
    lifeline_fd, socket_dir = int(args[0]), Path(args[1])
    if not is_harness_socket_dir(socket_dir):
        # Refused before the daemon starts, so a mistyped path never reaches a
        # recursive delete, and the daemon never binds outside a temp dir.
        sys.stderr.write(
            f"not a harness socket directory: {socket_dir.resolve()}\n"
        )
        return 2
    # Held for the whole of a parent-death stop. That stop is what makes the
    # daemon's main return, so taking the lock afterwards keeps the process
    # alive until the directory is gone; with no stop in flight it is free.
    stopping = threading.Lock()
    # Set once the daemon's main has returned or raised. A lifeline that fires
    # after that finds no daemon to stop, and must not replace its exit.
    daemon_done = threading.Event()

    def stop_for_parent() -> None:
        with stopping:
            on_parent_death(socket_dir, exit_process=exit_process, daemon_done=daemon_done)

    watch_lifeline(lifeline_fd, stop_for_parent)
    try:
        return daemon_main(args[2:])
    finally:
        daemon_done.set()
        with stopping:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
