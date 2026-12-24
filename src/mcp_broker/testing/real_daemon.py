"""The real broker daemon, run as a process on a temporary socket.

A client under test talks to the daemon an operator runs, not to a copy of it:
``mcp_broker.daemon serve`` reading a config file through the broker's own
loader, whose single upstream is ``upstream_script`` spawned over stdio. The
answers, the timeout path and the error answers are the daemon's own. What a
daemon cannot be asked to do on purpose comes from the upstream script's
``hang``, ``crash``, ``garbage`` and ``big`` tools, and from a real SIGKILL of
the daemon process.

``close`` proves the run left nothing behind: it stops a running daemon over
its socket, ends the process whether or not the stop worked, reaps with the
broker's own ``RuntimeReaper``, removes the socket directory, and raises when an
upstream outlived its daemon.

Every wait is bounded by a clock and fits inside the per-test timeout
(``PYTEST_TIMEOUT`` in ``mk/config.mk``), so a frozen daemon fails its test
with the harness's own message. A test process killed outright takes its
daemon with it through the lifeline ``daemon_launcher`` watches.

POSIX only (macOS and Linux). The lifeline goes to the daemon through
``pass_fds``, a frozen daemon is made with ``SIGSTOP``, the socket is
``AF_UNIX``, and ``mcp_broker.daemon`` imports ``fcntl`` for its lock. None of
that exists on Windows, and the harness tests skip there.
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from types import TracebackType
from typing import Any, Mapping

import yaml

import mcp_broker
from mcp_broker.client import ClientShim, ClientShimError
from mcp_broker.runtime_reaper import ReapReport, RuntimePaths, RuntimeReaper

UPSTREAM = "scripted"
PROFILE = "harness"
# The tree root ``mcp_broker`` is imported from. The scripted upstream runs
# here rather than in its state directory: code it imports resolves resource
# files from the process cwd, and mutmut's own ``Config.get`` reads
# ``./setup.cfg`` on import.
PROJECT_ROOT = Path(mcp_broker.__file__).resolve().parents[2]
MAX_TOOLS = 50
CALL_TIMEOUT_SECONDS = 10
# The per-test timeout is 30 seconds. Readiness gets half of it; a close of a
# frozen daemon waits one socket timeout for the stop before SIGKILL.
READY_SECONDS = 15.0
# Longer than CALL_TIMEOUT_SECONDS, so a call the daemon times out still
# reaches the caller as the daemon's own error answer.
SOCKET_TIMEOUT_SECONDS = 12.0
POLL_SECONDS = 0.05
KILL_SECONDS = 10.0
SOCKET_NAME = "broker.sock"
# Writes the harness's ownership inside the directory it made: the launcher's
# parent-death cleanup removes only a directory carrying it.
SOCKET_MARKER = ".mcp-broker-harness"
# macOS caps an AF_UNIX path near 104 bytes, and pytest's tmp_path alone can
# pass that, so the socket lives in a short directory of its own.
SOCKET_PARENT = Path("/tmp")
SOCKET_PREFIX = "mb-"
LAUNCHER = "mcp_broker.testing.daemon_launcher"
READY_REQUEST = b'{"id":"ready","method":"broker/health"}\n'
# Enough of the daemon's log to explain a failure; a reused directory's log can
# be large, and reading it whole while reporting the original error can exhaust
# the test process.
LOG_TAIL_BYTES = 64 * 1024
# The marker is a small JSON object. A bound read refuses a FIFO that never
# ends and a file that is not the marker the harness wrote.
MARKER_LIMIT_BYTES = 4096
OPEN_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
OPEN_MARKER_FLAGS = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
)


class HarnessError(RuntimeError):
    """The daemon did not come up, or something it owned outlived it."""


def _wait_bounded(process: subprocess.Popen[bytes], timeout: float) -> int:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError("timeout must be a positive number")
    return process.wait(timeout=timeout)


def _ready_remaining(deadline: float, *, now: float | None = None) -> float | None:
    left = deadline - (time.monotonic() if now is None else now)
    if left <= 0:
        return None
    return left


def _read_marker_at(directory_fd: int) -> dict[str, Any] | None:
    """The marker inside an open directory, or None when it is absent or odd.

    Opened relative to the directory's own descriptor, without following a
    symlink, and non-blocking, so a marker swapped for a FIFO with no writer
    cannot hold the closer open; a file that is not regular is refused.
    """
    try:
        descriptor = os.open(SOCKET_MARKER, OPEN_MARKER_FLAGS, dir_fd=directory_fd)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        data = os.read(descriptor, MARKER_LIMIT_BYTES)
    finally:
        os.close(descriptor)
    try:
        value = json.loads(data)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def read_marker(socket_dir: Path) -> dict[str, Any] | None:
    """The marker ``DaemonProcess`` wrote into ``socket_dir``, or None."""
    try:
        descriptor = os.open(socket_dir, OPEN_DIR_FLAGS)
    except OSError:
        return None
    try:
        return _read_marker_at(descriptor)
    finally:
        os.close(descriptor)


def directory_identity(path: Path) -> tuple[int, int] | None:
    """The device and inode of a directory, or None when it is not one."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return None
    return (info.st_dev, info.st_ino)


def socket_identity(path: Path) -> tuple[int, int, int] | None:
    """The device, inode and modification time of the socket path, or None.

    The modification time is part of the identity because Linux reuses the
    inode of a deleted ``AF_UNIX`` path when the next process binds it: device
    and inode alone would name a replacement listener as the daemon's own.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return None
    return (info.st_dev, info.st_ino, info.st_mtime_ns)


def marker_names_directory(
    marker: dict[str, Any] | None, identity: tuple[int, int] | None, socket_dir: Path
) -> bool:
    """Whether ``marker`` claims the directory at ``identity`` and path."""
    if marker is None or identity is None:
        return False
    return (
        marker.get("socket_path") == str(socket_dir / SOCKET_NAME)
        and (marker.get("dir_dev"), marker.get("dir_ino")) == identity
    )


def marker_names_socket(
    marker: dict[str, Any] | None, socket_path: Path
) -> bool:
    """Whether ``marker`` names the file now at ``socket_path``."""
    if marker is None:
        return False
    current = socket_identity(socket_path)
    if current is None:
        return False
    return current == (
        marker.get("socket_dev"),
        marker.get("socket_ino"),
        marker.get("socket_mtime_ns"),
    )


def _open_parent(path: Path) -> int | None:
    """A descriptor for ``path``'s parent, or None when it cannot be opened."""
    try:
        return os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return None


def _unlink_missing_ok(directory_fd: int, entry: str) -> None:
    """Unlink ``entry``; a name that is already gone is the outcome wanted.

    The daemon removes its own socket in its cleanup, which runs after it
    closes the connection the launcher reads to EOF, so both removals overlap
    and either can win the race for one name.
    """
    if type(directory_fd) is not int:
        raise TypeError("directory_fd must be an int")
    try:
        os.unlink(entry, dir_fd=directory_fd)
    except FileNotFoundError:
        return


def _remove_entry(directory_fd: int, entry: str) -> None:
    """Remove one entry of an open directory, never following a symlink.

    An entry that is gone before it can be looked at is already removed.
    """
    if type(directory_fd) is not int:
        raise TypeError("directory_fd must be an int")
    try:
        info = os.lstat(entry, dir_fd=directory_fd)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        child = os.open(
            entry,
            OPEN_DIR_FLAGS,
            dir_fd=directory_fd,
        )
        try:
            _clear_directory(child)
        finally:
            os.close(child)
        os.rmdir(entry, dir_fd=directory_fd)
    else:
        _unlink_missing_ok(directory_fd, entry)


def _clear_directory(directory_fd: int) -> None:
    """Remove every entry under an open directory, never following a symlink.

    Deleting through the descriptor rather than the path means a path swapped
    after the directory was proved cannot redirect the delete.
    """
    if type(directory_fd) is not int:
        raise TypeError("directory_fd must be an int")
    for entry in os.listdir(directory_fd):
        _remove_entry(directory_fd, entry)


def _verify_directory_name(
    parent_fd: int, name: str, identity: tuple[int, int], socket_dir: Path
) -> None:
    """Refuse when ``name`` no longer holds the directory the removal cleared.

    POSIX has no rmdir by descriptor, so the name is checked once more after
    the clear. A symlink or a different directory installed there since the
    open is not this harness's, and removing it would take what another
    process made.
    """
    if not isinstance(socket_dir, Path):
        raise TypeError("socket_dir must be a Path")
    current = os.lstat(name, dir_fd=parent_fd)
    if (
        not stat.S_ISDIR(current.st_mode)
        or (current.st_dev, current.st_ino) != identity
    ):
        raise HarnessError(
            "the socket directory is not the one this harness made: "
            f"{socket_dir}"
        )


def broker_config(
    *, runtime_root: Path, socket_path: Path, call_timeout_seconds: int
) -> dict[str, Any]:
    """The config the harness writes: one profile and one stdio upstream."""
    return {
        "runtime": {"root": str(runtime_root), "socket_path": str(socket_path)},
        "profiles": {PROFILE: {"max_tools": MAX_TOOLS}},
        "upstreams": {
            UPSTREAM: {
                "command": sys.executable,
                "args": ["-m", "mcp_broker.testing.upstream_script"],
                "working_dir": str(PROJECT_ROOT),
                "profiles": [PROFILE],
                "health": {"call_timeout_seconds": call_timeout_seconds},
            }
        },
    }


def daemon_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` with this package's source tree first on ``PYTHONPATH``.

    The daemon must run the tree the test imported. An installed copy of the
    package elsewhere on the interpreter's path would otherwise win.
    """
    source_root = str(Path(mcp_broker.__file__).resolve().parent.parent)
    inherited = environ.get("PYTHONPATH")
    path = os.pathsep.join((source_root, inherited)) if inherited else source_root
    return dict(environ) | {"PYTHONPATH": path}


class DaemonProcess:
    """One broker daemon process, started and stopped by the test that owns it."""

    def __init__(
        self,
        directory: Path,
        *,
        call_timeout_seconds: int = CALL_TIMEOUT_SECONDS,
        ready_seconds: float = READY_SECONDS,
        socket_timeout_seconds: float = SOCKET_TIMEOUT_SECONDS,
        socket_parent: Path = SOCKET_PARENT,
    ) -> None:
        # Absolute, so a test that later changes directory still has its log,
        # runtime state and reaper pointed at the tree it made.
        self.directory = directory.resolve()
        self.ready_seconds = ready_seconds
        self.socket_timeout_seconds = socket_timeout_seconds
        # Derived from the resolved directory, not the argument: every one of
        # these is read later, after a test may have changed directory.
        self.runtime_root = self.directory / "runtime"
        self.config_path = self.directory / "broker.yaml"
        self.log_path = self.directory / "daemon.log"
        self.socket_dir = Path(tempfile.mkdtemp(dir=socket_parent, prefix=SOCKET_PREFIX))
        self.socket_path = self.socket_dir / SOCKET_NAME
        try:
            # The mark of this harness's ownership, read by the launcher's
            # parent-death cleanup and by close() before either deletes or
            # stops anything. Written inside the guard, so a marker that cannot
            # be written does not leak the directory just made.
            self._write_marker()
            self.config_path.write_bytes(
                yaml.safe_dump(
                    broker_config(
                        runtime_root=self.runtime_root,
                        socket_path=self.socket_path,
                        call_timeout_seconds=call_timeout_seconds,
                    )
                ).encode()
            )
        except BaseException:
            # No caller holds a harness to close yet, so the directory goes here.
            if self.socket_dir.exists():
                shutil.rmtree(self.socket_dir)
            raise
        self.client = ClientShim(
            socket_path=self.socket_path,
            profile=PROFILE,
            timeout_seconds=socket_timeout_seconds,
        )
        self.process: subprocess.Popen[bytes] | None = None
        # The write end of the pipe the daemon watches. It is never written:
        # its closing, by close() or by this process dying, is the message.
        self._lifeline: int | None = None
        self._closed = False

    @property
    def requests_log(self) -> Path:
        """Where the upstream script records every request the daemon sent it."""
        return self.runtime_root / "state" / "upstreams" / UPSTREAM / "requests.jsonl"

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def __enter__(self) -> DaemonProcess:
        # Refused before the try: this harness belongs to an outer context, and
        # closing it here would take that context's daemon with it.
        if self.running:
            raise HarnessError("the daemon is already running")
        # A start that raises skips __exit__, so its cleanup happens here.
        try:
            self.start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def start(self) -> None:
        """Run ``mcp_broker.daemon serve`` and return once it answers on its socket.

        The daemon runs under ``daemon_launcher``, in the same process, which
        also watches the read end of a fresh lifeline pipe: if this process
        dies without closing the harness, the daemon stops itself.
        """
        if self.running:
            raise HarnessError("the daemon is already running")
        if self._closed:
            # Its close would return at once, so the new daemon would outlive
            # the harness that claims to own it.
            raise HarnessError("a closed harness cannot be started again")
        self._close_lifeline()
        read_end, self._lifeline = os.pipe()
        try:
            with self.log_path.open("ab") as log:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        LAUNCHER,
                        str(read_end),
                        str(self.socket_dir),
                        "serve",
                        "--runtime-root",
                        str(self.runtime_root),
                        "--socket-path",
                        str(self.socket_path),
                        "--config",
                        str(self.config_path),
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    env=daemon_environment(os.environ),
                    pass_fds=(read_end,),
                )
        except BaseException:
            # Nothing was spawned to watch the lifeline, and this harness may be
            # dropped without a close, so its write end goes here.
            self._close_lifeline()
            raise
        finally:
            os.close(read_end)
        self.process = process
        try:
            # The daemon's pid is known before it answers, which is what the
            # launcher's own cleanup uses to prove the directory is this daemon's.
            self._write_marker(daemon_pid=process.pid)
            self._await_ready(process)
        except BaseException:
            if process.poll() is None:
                process.kill()
                _wait_bounded(process, KILL_SECONDS)
            # No daemon is left to watch a lifeline this start opened, and a
            # caller may drop the harness without closing it.
            self._close_lifeline()
            raise

    def _await_ready(self, process: subprocess.Popen[bytes]) -> None:
        deadline = time.monotonic() + self.ready_seconds
        while (remaining := _ready_remaining(deadline)) is not None:
            if self._answers(timeout_seconds=min(self.socket_timeout_seconds, remaining)):
                # The daemon bound this socket and answered as this process.
                # Record both, so the launcher can prove the path it stops is
                # still the one this daemon bound and not a replacement.
                self._write_marker(daemon_pid=process.pid)
                return
            try:
                code = process.wait(timeout=POLL_SECONDS)
            except subprocess.TimeoutExpired:
                continue
            raise HarnessError(
                f"the daemon exited with {code} before it answered:\n{self._log()}"
            )
        process.kill()
        _wait_bounded(process, KILL_SECONDS)
        raise HarnessError(
            f"the daemon did not answer within {self.ready_seconds} seconds:\n{self._log()}"
        )

    def _write_marker(self, *, daemon_pid: int | None = None) -> None:
        """Write this harness's name into its socket directory.

        The marker names the creating process, the socket path, the directory's
        own device and inode, and, once the daemon has bound it, the socket's
        device, inode and modification time and the daemon's pid. Two harnesses
        never write the same marker, so a directory another one made is never
        accepted as this one's, and a rebound path that reused the inode is
        told apart by its modification time.
        """
        identity = directory_identity(self.socket_dir)
        if identity is None:
            raise HarnessError(
                f"the socket directory is not the one this harness made: {self.socket_dir}"
            )
        bound = socket_identity(self.socket_path) if daemon_pid is not None else None
        payload = {
            "harness_pid": os.getpid(),
            "daemon_pid": daemon_pid,
            "socket_path": str(self.socket_path),
            "dir_dev": identity[0],
            "dir_ino": identity[1],
            "socket_dev": None if bound is None else bound[0],
            "socket_ino": None if bound is None else bound[1],
            "socket_mtime_ns": None if bound is None else bound[2],
        }
        (self.socket_dir / SOCKET_MARKER).write_bytes(
            json.dumps(payload).encode()
        )

    def _socket_state(self) -> str:
        """Whether the stop may be sent to the path: owned, gone, or foreign.

        ``foreign`` means the marker does not name this harness's directory, or
        the file now at the socket path is not the one the daemon bound. A stop
        sent there would reach a broker this harness never started.
        """
        marker = read_marker(self.socket_dir)
        if not marker_names_directory(marker, directory_identity(self.socket_dir), self.socket_dir):
            return "foreign"
        if socket_identity(self.socket_path) is None:
            # The daemon's own socket file is gone; there is nothing for a stop
            # to reach, and the missing path is the ordinary failure to report.
            return "gone"
        if not marker_names_socket(marker, self.socket_path):
            return "foreign"
        return "owned"

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        request_id: int | str = 1,
    ) -> dict[str, Any]:
        """One request through the broker's own client shim, decoded.

        ``broker/health`` and ``broker/stop`` are answered before the JSON-RPC
        check, so the same envelope reaches them.
        """
        request: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            request["params"] = params
        payload = json.dumps(request).encode() + b"\n"
        return json.loads(self.client.forward_payload(payload))

    def stop(self) -> dict[str, Any]:
        """Ask the daemon to stop over its socket, and wait for the process to exit."""
        assert self.process is not None
        state = self._socket_state()
        if state == "foreign":
            # Whoever holds this path now is not the daemon this harness
            # started: a stop would end their broker.
            raise HarnessError(
                "the socket path is not the one this harness bound: "
                f"{self.socket_path}"
            )
        if state == "gone":
            # Do not connect to a path that already vanished; a replacement
            # listener appearing before connect() must never receive stop.
            raise ClientShimError(
                f"broker socket unavailable (gone before stop): {self.socket_path}"
            )
        answer = self.call("broker/stop", request_id="stop")
        code = _wait_bounded(self.process, self.socket_timeout_seconds)
        if code != 0:
            # The acknowledgement is not the whole stop: a daemon that answers
            # and then fails its own cleanup has not stopped cleanly.
            raise HarnessError(
                f"the daemon acknowledged the stop and exited {code}:\n{self._log()}"
            )
        return answer

    def kill(self) -> ReapReport:
        """SIGKILL the daemon, then reap what it left, as an operator would.

        The socket file stays where the dead daemon bound it, which is what a
        restart on the same path has to cope with.
        """
        assert self.process is not None
        self.process.kill()
        _wait_bounded(self.process, KILL_SECONDS)
        return self._reap()

    def close(self) -> None:
        """Stop a running daemon and prove nothing it owned is left.

        The process ends and the socket directory goes even when the stop
        raises; that error is then the one ``close`` raises. A second close
        does nothing: the path this harness made may belong to someone else by
        then, and removing it again would delete their directory.
        """
        if self._closed:
            return
        failures: list[BaseException] = []
        report: ReapReport | None = None
        try:
            if self.running:
                try:
                    self.stop()
                except BaseException as exc:  # recorded, the cleanup goes on
                    failures.append(exc)
            # Each step runs even when an earlier one failed: a skipped reap
            # leaves upstreams behind, and a skipped removal a directory.
            for step in (self._end_process, self._close_lifeline):
                try:
                    step()
                except BaseException as exc:
                    failures.append(exc)
            try:
                report = self._reap()
            except BaseException as exc:
                failures.append(exc)
            try:
                self._remove_socket_dir()
            except BaseException as exc:
                failures.append(exc)
        finally:
            # Marked closed whatever happened: this harness owns that path for
            # one close, and a retry could delete whoever holds it now.
            self._closed = True
        if report is not None and report.killed_orphans:
            failures.append(
                HarnessError(
                    "upstreams outlived the daemon and were killed: "
                    + ", ".join(report.killed_orphans)
                )
            )
        if report is not None and report.unproven_orphans:
            # A group the reaper refused to signal was not proved to be gone.
            # An upstream that outlived its daemon breaks the harness promise
            # whether or not the reaper could identify it.
            failures.append(
                HarnessError(
                    "upstreams outlived the daemon and could not be identified: "
                    + ", ".join(report.unproven_orphans)
                )
            )
        if failures:
            raise failures[0]

    def _remove_socket_dir(self) -> None:
        """Remove the socket directory this harness made, and nothing else.

        The directory carries a marker naming the harness that made it. The
        marker is read through the same descriptor the removal uses, and the
        directory's device and inode are compared to the ones the marker names,
        so a path swapped between the check and the delete cannot redirect it.
        """
        parent_fd = _open_parent(self.socket_dir)
        if parent_fd is None:
            return
        try:
            try:
                directory_fd = os.open(
                    self.socket_dir.name,
                    OPEN_DIR_FLAGS,
                    dir_fd=parent_fd,
                )
            except OSError as exc:
                if not isinstance(exc, FileNotFoundError):
                    raise HarnessError(
                        f"the socket directory could not be read: {exc}"
                    ) from exc
                # Gone before it could be opened: the removal has its outcome.
                raise
            try:
                info = os.fstat(directory_fd)
                marker = _read_marker_at(directory_fd)
                if not marker_names_directory(
                    marker, (info.st_dev, info.st_ino), self.socket_dir
                ):
                    raise HarnessError(
                        "the socket directory is not the one this harness made: "
                        f"{self.socket_dir}"
                    )
                try:
                    _clear_directory(directory_fd)
                except OSError as exc:
                    raise HarnessError(
                        f"the socket directory could not be removed: {exc}"
                    ) from exc
            finally:
                os.close(directory_fd)
            # The name, not the descriptor, is removed: POSIX has no rmdir by
            # fd. It is checked once more against the inode this removal
            # cleared, so a directory swapped into the name after the clear is
            # not the one that goes.
            _verify_directory_name(
                parent_fd,
                self.socket_dir.name,
                (info.st_dev, info.st_ino),
                self.socket_dir,
            )
            os.rmdir(self.socket_dir.name, dir_fd=parent_fd)
        except FileNotFoundError:
            # Gone between the open and the delete: another process removed it,
            # which is the outcome this removal wanted.
            return
        finally:
            os.close(parent_fd)

    def _end_process(self) -> None:
        """SIGKILL a daemon the stop did not end.

        The daemon installs no SIGTERM handler, so SIGTERM would end it as
        abruptly as SIGKILL and add a wait for nothing; what it leaves is
        reaped right after.
        """
        process = self.process
        if process is not None and process.poll() is None:
            process.kill()
            _wait_bounded(process, KILL_SECONDS)

    def _close_lifeline(self) -> None:
        if self._lifeline is not None:
            os.close(self._lifeline)
            self._lifeline = None

    def _answers(self, *, timeout_seconds: float) -> bool:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a positive number")
        probe = replace(self.client, timeout_seconds=timeout_seconds)
        try:
            answer = probe.forward_payload(READY_REQUEST)
        except ClientShimError:
            return False
        if not answer:
            # A connection closed without a word is a daemon not serving yet.
            return False
        try:
            payload = json.loads(answer)
        except (UnicodeDecodeError, ValueError):
            return False
        result = payload.get("result") if isinstance(payload, dict) else None
        # The health answer names the process that sent it: a listener someone
        # else left on this path is not the daemon this start spawned.
        return (isinstance(result, dict) and self.process is not None
                and result.get("pid") == self.process.pid)

    def _reap(self) -> ReapReport:
        return RuntimeReaper(RuntimePaths.from_root(self.runtime_root)).reap()

    def _log(self) -> str:
        """The tail of the daemon's log, enough for a message, never the file."""
        try:
            with self.log_path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - LOG_TAIL_BYTES))
                return handle.read().decode(errors="replace")
        except OSError as exc:
            return f"(the daemon log could not be read: {exc})"
