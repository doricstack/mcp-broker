"""The launcher that ends a harness daemon when its parent dies.

The launcher's pieces run here in this process against real pipes and a real
daemon. A stop sent from this process proves nothing about the stop the
launcher sends from inside the daemon whose parent died, so that path runs only
for real: ``test_a_sigkilled_test_process_takes_its_daemon_upstream_and_socket_dir_with_it``
in ``tests/journey/test_testing_real_daemon_failures_contract.py`` SIGKILLs a
test process and checks its daemon stopped itself cleanly.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Callable

import pytest

from tests.support.platforms import skip_module_without_posix_harness, skip_when_root

skip_module_without_posix_harness()

from mcp_broker.testing import daemon_launcher
from mcp_broker.testing.daemon_launcher import (
    PARENT_DIED_EXIT,
    USAGE,
    _owns_socket,
    _remove_socket_dir,
    main,
    on_parent_death,
    watch_lifeline,
)
from mcp_broker.testing.real_daemon import (
    SOCKET_MARKER,
    SOCKET_NAME,
    SOCKET_PARENT,
    SOCKET_PREFIX,
    DaemonProcess,
)

pytestmark = pytest.mark.journey

PROTOCOL_VERSION = "2025-11-25"
# An upper bound on a thread or process finishing, never asserted.
LOAD_SLACK_SECONDS = 20.0
ANSWER = b'{"id":"parent-died","result":{"stopping":true}}\n'


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_until(condition: Any) -> None:
    deadline = time.monotonic() + LOAD_SLACK_SECONDS
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.02)


def _write_marker(directory: Path, *, daemon_pid: int | None = None) -> None:
    """Write the marker a harness writes, naming this directory and its socket."""
    info = directory.lstat()
    socket_path = directory / SOCKET_NAME
    try:
        bound = socket_path.lstat()
    except OSError:
        bound = None
    (directory / SOCKET_MARKER).write_text(
        json.dumps(
            {
                "harness_pid": os.getpid(),
                "daemon_pid": daemon_pid,
                "socket_path": str(socket_path),
                "dir_dev": info.st_dev,
                "dir_ino": info.st_ino,
                "socket_dev": None if bound is None else bound.st_dev,
                "socket_ino": None if bound is None else bound.st_ino,
                "socket_mtime_ns": None if bound is None else bound.st_mtime_ns,
            }
        ),
        encoding="utf-8",
    )


def _socket_dir() -> Path:
    directory = Path(tempfile.mkdtemp(dir=SOCKET_PARENT, prefix=SOCKET_PREFIX))
    # The harness writes this when it makes the directory; the cleanup reads it.
    _write_marker(directory, daemon_pid=os.getpid())
    return directory


def _read_request(connection: socket.socket) -> bytes:
    request = b""
    while not request.endswith(b"\n"):
        chunk = connection.recv(4096)
        if not chunk:
            break
        request += chunk
    return request


def _fake_daemon(
    socket_dir: Path, handle: Callable[[socket.socket], None]
) -> tuple[socket.socket, threading.Thread]:
    """A real ``AF_UNIX`` listener at the path the launcher stops, standing in
    for a listener that answers the stop. It accepts one connection and hands
    it to ``handle``."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_dir / SOCKET_NAME))
    listener.listen()
    # The marker names this socket and this process, so it is the socket the
    # launcher is allowed to stop.
    _write_marker(socket_dir, daemon_pid=os.getpid())

    def serve() -> None:
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        with connection:
            handle(connection)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener, thread


def _close_fake_daemon(listener: socket.socket, thread: threading.Thread) -> None:
    with contextlib.suppress(OSError):
        listener.shutdown(socket.SHUT_RDWR)
    listener.close()
    thread.join(LOAD_SLACK_SECONDS)


def _new_lifeline_threads(before: set[int | None]) -> list[threading.Thread]:
    return [
        thread
        for thread in threading.enumerate()
        if thread.name == "mcp-broker-lifeline" and thread.ident not in before
    ]


def test_the_lifeline_fires_only_once_its_write_end_closes() -> None:
    read_end, write_end = os.pipe()
    fired = threading.Event()

    thread = watch_lifeline(read_end, fired.set)

    assert thread.daemon
    assert thread.name == "mcp-broker-lifeline"
    assert not fired.wait(0.2)
    os.write(write_end, b"\xff")
    os.close(write_end)
    thread.join(LOAD_SLACK_SECONDS)
    assert fired.is_set()


def test_parent_death_with_no_daemon_listening_removes_the_dir_and_exits() -> None:
    socket_dir = _socket_dir()
    exits: list[int] = []
    try:
        (socket_dir / "leftover").write_text("", encoding="utf-8")

        on_parent_death(socket_dir, timeout_seconds=1, exit_process=exits.append)

        assert exits == [PARENT_DIED_EXIT]
        assert not socket_dir.exists()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_no_stop_means_no_wait_for_the_daemon_to_return() -> None:
    """Nothing asked a daemon that never heard a stop to return, so waiting for
    its main would only keep it serving, and starting upstreams, for the whole
    stop timeout before the fallback exit."""
    socket_dir = _socket_dir()
    done = threading.Event()
    exits: list[int] = []
    try:
        started = time.monotonic()
        on_parent_death(
            socket_dir,
            timeout_seconds=5,
            exit_process=exits.append,
            daemon_done=done,
        )
        elapsed = time.monotonic() - started

        assert elapsed < 1, "a daemon never asked to stop is not waited on"
        assert exits == [PARENT_DIED_EXIT]
        assert not socket_dir.exists()
    finally:
        done.set()
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_parent_death_stops_the_real_daemon_and_wakes_its_own_accept(
    tmp_path: Path,
) -> None:
    """The lifeline closing is a parent death: the launcher, running inside the
    daemon process, sends the stop over the real daemon's socket and removes
    the directory once that daemon has answered and woken its own ``accept``.

    The thread that logs ``daemon.stopped`` proves the wake: the serve thread
    writes it once its blocked ``accept`` returns, while the main thread writes
    it only after its five-second join gave up.
    """
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    try:
        assert harness.call("broker/health")["result"]["pid"] == harness.process.pid

        harness._close_lifeline()

        assert harness.process.wait(LOAD_SLACK_SECONDS) == 0
        records = [
            json.loads(line)
            for line in (harness.runtime_root / "logs" / "broker.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        stopped = [record for record in records if record["event"] == "daemon.stopped"]
        assert [record["thread"] for record in stopped] == ["mcp-broker-daemon"]
        assert not harness.socket_dir.exists(), (
            f"the launcher left {sorted(p.name for p in harness.socket_dir.iterdir())}"
            f"\n{harness._log()}"
        )
    finally:
        harness.close()


def test_the_directory_goes_only_after_an_acknowledged_stop_has_finished() -> None:
    """The daemon unlinks its socket after it answers the stop, and that
    unlink lands in the directory being cleared. After an acknowledged stop
    the removal waits for the daemon's main to return, which it does only
    after its cleanup, so the clear cannot race it."""
    socket_dir = _socket_dir()
    done = threading.Event()
    exits: list[int] = []

    def answer(connection: socket.socket) -> None:
        _read_request(connection)
        connection.sendall(ANSWER)

    listener, daemon_thread = _fake_daemon(socket_dir, answer)
    thread = threading.Thread(
        target=on_parent_death,
        args=(socket_dir,),
        kwargs={
            "timeout_seconds": 5,
            "exit_process": exits.append,
            "daemon_done": done,
        },
    )
    thread.start()
    try:
        # Long enough that a removal happening at once would have finished.
        settle = time.monotonic() + 0.5
        while time.monotonic() < settle:
            time.sleep(0.01)
        assert thread.is_alive(), "the stop finished while the daemon was still running"
        assert socket_dir.exists(), "the directory went before the daemon was done"

        done.set()
        thread.join(LOAD_SLACK_SECONDS)

        assert not thread.is_alive()
        assert not socket_dir.exists()
        assert exits == [], "a daemon that has finished needs no fallback exit"
    finally:
        done.set()
        thread.join(LOAD_SLACK_SECONDS)
        _close_fake_daemon(listener, daemon_thread)
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_a_daemon_that_never_finishes_is_waited_on_only_until_the_deadline() -> None:
    """A deadline already spent is not a wait: the frozen daemon is ended by
    the fallback exit, and the directory removal is still attempted."""
    socket_dir = _socket_dir()
    done = threading.Event()
    exits: list[int] = []
    try:
        started = time.monotonic()
        on_parent_death(
            socket_dir,
            timeout_seconds=0,
            exit_process=exits.append,
            daemon_done=done,
        )
        elapsed = time.monotonic() - started

        assert elapsed < 0.5
        assert exits == [PARENT_DIED_EXIT]
        assert not socket_dir.exists()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_an_acknowledged_stop_with_no_done_event_does_not_wait() -> None:
    """A daemon whose main the caller cannot observe has no event to wait on,
    so an acknowledged stop goes straight to the removal."""
    socket_dir = _socket_dir()
    exits: list[int] = []

    def answer(connection: socket.socket) -> None:
        _read_request(connection)
        connection.sendall(ANSWER)

    listener, daemon_thread = _fake_daemon(socket_dir, answer)
    try:
        started = time.monotonic()
        on_parent_death(socket_dir, timeout_seconds=5, exit_process=exits.append)
        elapsed = time.monotonic() - started

        assert elapsed < 1
        assert exits == [], "an acknowledged stop needs no fallback exit"
        assert not socket_dir.exists()
    finally:
        _close_fake_daemon(listener, daemon_thread)
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_an_acknowledged_stop_waits_for_the_daemon_only_until_the_deadline() -> None:
    """A daemon that answered the stop but whose main does not return within
    the stop timeout is waited on no longer: the removal is attempted and the
    launcher returns rather than blocking forever."""
    socket_dir = _socket_dir()
    done = threading.Event()
    exits: list[int] = []

    def answer(connection: socket.socket) -> None:
        _read_request(connection)
        connection.sendall(ANSWER)

    listener, daemon_thread = _fake_daemon(socket_dir, answer)
    try:
        started = time.monotonic()
        on_parent_death(
            socket_dir,
            timeout_seconds=0.5,
            exit_process=exits.append,
            daemon_done=done,
        )
        elapsed = time.monotonic() - started

        assert elapsed >= 0.4, "the daemon's main was not waited on at all"
        assert elapsed < 3
        assert exits == [PARENT_DIED_EXIT], "daemon hung past deadline after stop ack; fallback exit required"
        assert not socket_dir.exists()
    finally:
        done.set()
        _close_fake_daemon(listener, daemon_thread)
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_parent_death_does_not_stop_a_listener_that_replaced_the_daemon() -> None:
    """A listener now holding the socket path is not the socket the marker
    names. Sending it the parent-death stop would end a broker this daemon
    never started, and its answer would suppress the fallback exit."""
    socket_dir = _socket_dir()
    path = socket_dir / SOCKET_NAME
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.bind(str(path))
    # The marker now names the probe's socket file, the one the daemon would
    # have bound.
    _write_marker(socket_dir, daemon_pid=os.getpid())
    probe.close()
    path.unlink()
    replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    replacement.bind(str(path))
    replacement.listen(1)
    replacement.setblocking(False)
    exits: list[int] = []
    try:
        on_parent_death(socket_dir, timeout_seconds=1, exit_process=exits.append)

        assert exits == [PARENT_DIED_EXIT]
        with pytest.raises(BlockingIOError):
            connection = replacement.accept()
            connection.close()
        assert not socket_dir.exists()
    finally:
        replacement.close()
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_parent_death_does_not_stop_a_rebound_socket_that_reused_the_inode() -> None:
    """On Linux the inode of a deleted ``AF_UNIX`` path is reused by the next
    bind, so the replacement's device and inode match the marker. The
    modification time is the identity that still tells them apart; without it
    the launcher stops a listener this daemon never started."""
    socket_dir = _socket_dir()
    path = socket_dir / SOCKET_NAME
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.bind(str(path))
    bound_mtime_ns = path.lstat().st_mtime_ns
    probe.close()
    path.unlink()
    replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    replacement.bind(str(path))
    replacement.listen(1)
    replacement.setblocking(False)
    # The marker names the replacement's device and inode, as Linux's reuse
    # leaves them, and the modification time of the file the daemon bound.
    _write_marker(socket_dir, daemon_pid=os.getpid())
    marker = json.loads((socket_dir / SOCKET_MARKER).read_text(encoding="utf-8"))
    marker["socket_mtime_ns"] = bound_mtime_ns
    (socket_dir / SOCKET_MARKER).write_text(json.dumps(marker), encoding="utf-8")
    exits: list[int] = []
    try:
        on_parent_death(socket_dir, timeout_seconds=1, exit_process=exits.append)

        assert exits == [PARENT_DIED_EXIT]
        with pytest.raises(BlockingIOError):
            connection = replacement.accept()
            connection.close()
        assert not socket_dir.exists()
    finally:
        replacement.close()
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_parent_death_reads_the_stop_to_eof_before_it_is_done() -> None:
    """An answer is not the end of the stop: the daemon closes the connection
    only once it has woken its ``accept``. One that answers and never closes
    is treated as frozen."""
    socket_dir = _socket_dir()
    release = threading.Event()
    exits: list[int] = []

    def answer_and_hold(connection: socket.socket) -> None:
        _read_request(connection)
        connection.sendall(ANSWER)
        release.wait(LOAD_SLACK_SECONDS)

    listener, thread = _fake_daemon(socket_dir, answer_and_hold)
    try:
        on_parent_death(socket_dir, timeout_seconds=1, exit_process=exits.append)

        assert exits == [PARENT_DIED_EXIT]
        assert not socket_dir.exists()
    finally:
        release.set()
        _close_fake_daemon(listener, thread)
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_parent_death_bounds_the_whole_stop_not_each_read() -> None:
    """A daemon that keeps trickling bytes never lets a per-read timeout
    fire; the stop as a whole still ends at ``timeout_seconds``."""
    socket_dir = _socket_dir()
    release = threading.Event()
    exits: list[int] = []
    trickle_seconds = 6.0

    def trickle(connection: socket.socket) -> None:
        _read_request(connection)
        deadline = time.monotonic() + trickle_seconds
        while time.monotonic() < deadline and not release.wait(0.2):
            try:
                connection.sendall(b" ")
            except OSError:
                return

    listener, thread = _fake_daemon(socket_dir, trickle)
    try:
        started = time.monotonic()
        on_parent_death(socket_dir, timeout_seconds=1, exit_process=exits.append)
        elapsed = time.monotonic() - started

        # The exit code alone does not prove the deadline: the peer trickles
        # for six seconds and then closes, which produces the same fallback
        # exit. Returning in about the timeout, while the peer is still
        # trickling, is what only a whole-stop deadline gives.
        assert elapsed < trickle_seconds / 2
        assert exits == [PARENT_DIED_EXIT]
        assert not socket_dir.exists()
    finally:
        release.set()
        _close_fake_daemon(listener, thread)
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_a_symlink_is_never_a_harness_socket_dir(tmp_path: Path) -> None:
    real = tmp_path / (SOCKET_PREFIX + "real")
    real.mkdir()
    _write_marker(real, daemon_pid=os.getpid())
    link = tmp_path / (SOCKET_PREFIX + "link")
    link.symlink_to(real)
    other = tmp_path / "not-prefixed"
    other.mkdir()
    _write_marker(other, daemon_pid=os.getpid())

    assert daemon_launcher.is_harness_socket_dir(link) is False
    assert daemon_launcher.is_harness_socket_dir(other) is False
    assert daemon_launcher.is_harness_socket_dir(real) is True
    assert daemon_launcher.OPEN_DIR_FLAGS == (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    )

    shutil.rmtree(real, ignore_errors=True)
    shutil.rmtree(other, ignore_errors=True)


def test_removal_without_an_openable_parent_does_nothing(tmp_path: Path) -> None:
    _remove_socket_dir(tmp_path / "gone-parent" / (SOCKET_PREFIX + "socket"))

    assert not (tmp_path / "gone-parent").exists()


def test_a_socket_dir_gone_before_the_open_is_not_an_error(tmp_path: Path) -> None:
    _remove_socket_dir(tmp_path / (SOCKET_PREFIX + "gone"))


def test_a_path_that_is_not_a_directory_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / (SOCKET_PREFIX + "file")
    path.write_text("not a directory", encoding="utf-8")

    _remove_socket_dir(path)

    assert path.read_text(encoding="utf-8") == "not a directory"
    assert capsys.readouterr().err == (
        "refusing to remove a directory that is not a harness socket dir: "
        f"{path.resolve()}\n"
    )


def test_a_directory_without_the_harness_name_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The marker proves ownership; the name and depth are the second
    condition, so a marker planted in an ordinary directory removes nothing."""
    directory = tmp_path / "not-a-harness-name"
    directory.mkdir()
    (directory / "keep.txt").write_text("kept", encoding="utf-8")
    _write_marker(directory, daemon_pid=os.getpid())

    _remove_socket_dir(directory)

    assert (directory / "keep.txt").read_text(encoding="utf-8") == "kept"
    assert "not a harness socket dir" in capsys.readouterr().err
    shutil.rmtree(directory, ignore_errors=True)


def test_a_socket_dir_that_cannot_be_removed_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    skip_when_root("root may delete inside a directory it cannot write")
    parent = tmp_path / "sockets"
    parent.mkdir()
    directory = parent / (SOCKET_PREFIX + "locked")
    directory.mkdir()
    (directory / "keep.txt").write_text("kept", encoding="utf-8")
    _write_marker(directory, daemon_pid=os.getpid())
    os.chmod(parent, 0o500)
    try:
        _remove_socket_dir(directory)
    finally:
        os.chmod(parent, 0o700)

    assert directory.exists(), "the refusal leaves the directory for a human"
    assert "the harness socket directory could not be removed" in (
        capsys.readouterr().err
    )
    shutil.rmtree(parent, ignore_errors=True)


def test_ownership_refuses_a_marker_that_names_another_directory(
    tmp_path: Path,
) -> None:
    directory = tmp_path / (SOCKET_PREFIX + "foreign")
    directory.mkdir()
    _write_marker(directory, daemon_pid=os.getpid())
    marker = json.loads((directory / SOCKET_MARKER).read_text(encoding="utf-8"))
    marker["dir_ino"] += 1
    (directory / SOCKET_MARKER).write_text(json.dumps(marker), encoding="utf-8")

    assert _owns_socket(directory) is False
    assert _owns_socket(tmp_path / "missing-socket-dir") is False
    no_marker = tmp_path / (SOCKET_PREFIX + "no-marker")
    no_marker.mkdir()
    assert _owns_socket(no_marker) is False
    link = tmp_path / (SOCKET_PREFIX + "link-owned")
    link.symlink_to(directory)
    assert _owns_socket(link) is False

    shutil.rmtree(directory, ignore_errors=True)
    shutil.rmtree(no_marker, ignore_errors=True)


def test_parent_death_refuses_an_answer_past_the_stop_response_limit() -> None:
    """A listener that streams bytes instead of a small acknowledgement is not
    the daemon. The stop stops reading at the limit and the fallback exit runs
    rather than buffering whatever the listener sends."""
    socket_dir = _socket_dir()
    release = threading.Event()
    exits: list[int] = []

    def flood(connection: socket.socket) -> None:
        _read_request(connection)
        try:
            connection.sendall(b"x" * (daemon_launcher.MAX_STOP_RESPONSE_BYTES * 2))
        except OSError:
            return
        release.wait(LOAD_SLACK_SECONDS)

    listener, thread = _fake_daemon(socket_dir, flood)
    try:
        on_parent_death(socket_dir, timeout_seconds=5, exit_process=exits.append)

        assert exits == [PARENT_DIED_EXIT]
        assert not socket_dir.exists()
    finally:
        release.set()
        _close_fake_daemon(listener, thread)
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_time_left_refuses_a_deadline_that_has_passed() -> None:
    with pytest.raises(TimeoutError) as raised:
        daemon_launcher._time_left(10.0, now=10.0)
    assert str(raised.value) == "the parent-death stop ran past its deadline"
    with pytest.raises(TimeoutError) as past:
        daemon_launcher._time_left(time.monotonic() - 1)
    assert str(past.value) == "the parent-death stop ran past its deadline"

    assert daemon_launcher._time_left(10.5, now=10.0) == pytest.approx(0.5)
    assert 0 < daemon_launcher._time_left(time.monotonic() + 5) <= 5


def test_parent_death_after_the_daemon_returned_does_not_end_the_process() -> None:
    """A daemon that already stopped cannot be reached, and that is not a
    frozen daemon: the code it returned stands."""
    socket_dir = _socket_dir()
    exits: list[int] = []
    daemon_done = threading.Event()
    daemon_done.set()
    try:
        on_parent_death(
            socket_dir, timeout_seconds=1, exit_process=exits.append, daemon_done=daemon_done
        )

        assert exits == []
        assert not socket_dir.exists()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def _fire_lifeline_after_main(
    socket_dir: Path, daemon_args: list[str], exits: list[int]
) -> Any:
    """Run the launcher's main with the daemon command, then close the
    lifeline and wait for the stop it sends. ``socket_dir`` has nothing
    listening, so that stop cannot reach a daemon; what it does then is the
    point. Returns what main returned, or the exception it raised."""
    read_end, write_end = os.pipe()
    before = {thread.ident for thread in threading.enumerate()}
    try:
        try:
            outcome: Any = main(
                [str(read_end), str(socket_dir), *daemon_args], exit_process=exits.append
            )
        except Exception as exc:
            outcome = exc
        lifelines = _new_lifeline_threads(before)
        os.close(write_end)
        for thread in lifelines:
            thread.join(LOAD_SLACK_SECONDS)
        assert len(lifelines) == 1
        assert not lifelines[0].is_alive()
        return outcome
    finally:
        with contextlib.suppress(OSError):
            os.close(write_end)


def test_a_lifeline_that_fires_after_the_daemon_raised_leaves_its_error_alone() -> None:
    """``status`` against a socket that is not there raises from the client
    request; the lifeline that fires afterwards must not end the process."""
    socket_dir = _socket_dir()
    exits: list[int] = []
    try:
        outcome = _fire_lifeline_after_main(
            socket_dir,
            [
                "status",
                "--runtime-root",
                str(socket_dir / "runtime"),
                "--socket-path",
                str(socket_dir / "absent.sock"),
            ],
            exits,
        )

        assert isinstance(outcome, FileNotFoundError)
        # The mutation run renames the function and keeps its name inside the new one.
        assert "_client_request" in traceback.extract_tb(outcome.__traceback__)[-1].name
        assert exits == []
        assert not socket_dir.exists()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_a_lifeline_that_fires_after_the_daemon_returned_leaves_its_exit_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``status`` against a live daemon returns 0; the lifeline that fires
    afterwards finds nothing at its own socket dir and must not end the
    process."""
    socket_dir = _socket_dir()
    exits: list[int] = []
    try:
        with DaemonProcess(tmp_path) as harness:
            assert harness.process is not None
            outcome = _fire_lifeline_after_main(
                socket_dir,
                [
                    "status",
                    "--runtime-root",
                    str(harness.runtime_root),
                    "--socket-path",
                    str(harness.socket_path),
                ],
                exits,
            )
            status = json.loads(capsys.readouterr().out)

            assert outcome == 0
            assert status["result"]["pid"] == harness.process.pid
            assert harness.process.poll() is None
        assert exits == []
        assert not socket_dir.exists()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_main_without_a_lifeline_and_a_socket_dir_prints_usage(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["3"]) == 2

    assert capsys.readouterr().err == USAGE


def test_the_module_entry_point_reads_sys_argv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    saved = sys.argv
    sys.argv = [daemon_launcher.__file__]
    try:
        with pytest.raises(SystemExit) as raised:
            runpy.run_path(daemon_launcher.__file__, run_name="__main__")
    finally:
        sys.argv = saved

    assert raised.value.code == 2
    assert capsys.readouterr().err == USAGE

    bystander = tmp_path / "bystander"
    bystander.mkdir()
    sys.argv = [daemon_launcher.__file__, "3", str(bystander)]
    try:
        with pytest.raises(SystemExit) as raised_two:
            runpy.run_path(daemon_launcher.__file__, run_name="__main__")
    finally:
        sys.argv = saved

    assert raised_two.value.code == 2
    assert "not a harness socket directory" in capsys.readouterr().err

    sys.argv = [daemon_launcher.__file__, "3", str(bystander)]
    try:
        assert main() == 2
    finally:
        sys.argv = saved
    assert "not a harness socket directory" in capsys.readouterr().err

    done = threading.Event()
    started = time.monotonic()
    daemon_launcher._wait_until_done(done, time.monotonic() - 1.0)
    assert time.monotonic() - started < 0.5


def test_main_runs_the_daemon_command_and_watches_the_lifeline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``status`` returns at once, so the daemon command runs in this process.

    The lifeline then fires against a directory another process's daemon owns.
    The marker names that daemon's pid, not this process's, so the stop is
    refused: the lifeline must not end a broker it did not start.
    """
    exits: list[int] = []
    with DaemonProcess(tmp_path) as harness:
        assert harness.process is not None
        read_end, write_end = os.pipe()
        before = {thread.ident for thread in threading.enumerate()}

        code = main(
            [
                str(read_end),
                str(harness.socket_dir),
                "status",
                "--runtime-root",
                str(harness.runtime_root),
                "--socket-path",
                str(harness.socket_path),
            ],
            exit_process=exits.append,
        )
        status = json.loads(capsys.readouterr().out)
        os.close(write_end)
        for thread in _new_lifeline_threads(before):
            thread.join(LOAD_SLACK_SECONDS)

        assert code == 0
        assert status["result"]["pid"] == harness.process.pid
        assert harness.process.poll() is None, "the lifeline stopped a daemon it did not start"
        assert harness.socket_dir.exists(), "the lifeline removed a directory it did not make"
        assert exits == []


def test_a_close_with_no_answer_is_not_a_stop() -> None:
    """The daemon's own handler can close the stop connection on an error.

    An EOF is not proof the daemon stopped: treating it as one returns from
    the lifeline thread while ``daemon_main`` still waits, and the directory
    removal that follows leaves it unreachable for good.
    """
    socket_dir = _socket_dir()
    exits: list[int] = []

    def close_without_answering(connection: socket.socket) -> None:
        _read_request(connection)

    listener, thread = _fake_daemon(socket_dir, close_without_answering)
    try:
        on_parent_death(socket_dir, timeout_seconds=1, exit_process=exits.append)

        assert exits == [PARENT_DIED_EXIT]
    finally:
        _close_fake_daemon(listener, thread)
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_a_directory_that_is_not_a_harness_socket_dir_is_not_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The path arrives on argv and is deleted recursively; a plain directory
    named on the command line must survive it."""
    bystander = tmp_path / "bystander"
    bystander.mkdir()
    (bystander / "keep.txt").write_text("kept", encoding="utf-8")
    exits: list[int] = []

    on_parent_death(bystander, timeout_seconds=1, exit_process=exits.append)

    assert exits == [PARENT_DIED_EXIT]
    assert (bystander / "keep.txt").read_text(encoding="utf-8") == "kept"
    assert "refusing to remove a directory that is not a harness socket dir" in (
        capsys.readouterr().err
    )


def test_a_prefixed_directory_without_the_marker_is_not_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The prefix and depth alone would also pass a user directory that happens
    to be named `mb-backup`; only the marker makes it the harness's."""
    bystander = tmp_path / "mb-backup"
    bystander.mkdir()
    (bystander / "keep.txt").write_text("kept", encoding="utf-8")
    exits: list[int] = []

    on_parent_death(bystander, timeout_seconds=1, exit_process=exits.append)

    assert exits == [PARENT_DIED_EXIT]
    assert (bystander / "keep.txt").read_text(encoding="utf-8") == "kept"
    assert "refusing to remove" in capsys.readouterr().err


def test_a_symlinked_socket_dir_is_not_removed_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    real = tmp_path / "mb-real"
    real.mkdir()
    (real / SOCKET_MARKER).write_text("", encoding="utf-8")
    (real / "keep.txt").write_text("kept", encoding="utf-8")
    link = tmp_path / "mb-link"
    link.symlink_to(real)
    exits: list[int] = []

    on_parent_death(link, timeout_seconds=1, exit_process=exits.append)

    assert exits == [PARENT_DIED_EXIT]
    assert (real / "keep.txt").read_text(encoding="utf-8") == "kept"
    assert "refusing to remove" in capsys.readouterr().err


def test_an_error_reply_is_not_a_stop_acknowledgement() -> None:
    """A listener that answers with an error has not stopped the daemon, so the
    fallback exit runs rather than the parent-death path believing it ended."""
    socket_dir = _socket_dir()
    exits: list[int] = []

    def answer_error(connection: socket.socket) -> None:
        connection.sendall(b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600}}\n')

    listener, server = _fake_daemon(socket_dir, answer_error)
    try:
        on_parent_death(socket_dir, timeout_seconds=5, exit_process=exits.append)
        assert exits == [PARENT_DIED_EXIT]
    finally:
        _close_fake_daemon(listener, server)
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_parent_death_accumulates_chunked_acknowledgement_up_to_exact_limit() -> None:
    socket_dir = _socket_dir()
    exits: list[int] = []

    def answer_split_json(connection: socket.socket) -> None:
        _read_request(connection)
        connection.sendall(ANSWER[:10])
        time.sleep(0.05)
        connection.sendall(ANSWER[10:])

    listener, server = _fake_daemon(socket_dir, answer_split_json)
    try:
        on_parent_death(socket_dir, timeout_seconds=5, exit_process=exits.append)

        assert exits == []
        assert not socket_dir.exists()
    finally:
        _close_fake_daemon(listener, server)
        shutil.rmtree(socket_dir, ignore_errors=True)

    exact_dir = _socket_dir()
    exact_exits: list[int] = []
    padded = b" " * (daemon_launcher.MAX_STOP_RESPONSE_BYTES - len(ANSWER)) + ANSWER
    assert len(padded) == daemon_launcher.MAX_STOP_RESPONSE_BYTES

    def answer_exact_limit(connection: socket.socket) -> None:
        _read_request(connection)
        connection.sendall(padded)

    exact_listener, exact_server = _fake_daemon(exact_dir, answer_exact_limit)
    try:
        on_parent_death(exact_dir, timeout_seconds=5, exit_process=exact_exits.append)

        assert exact_exits == []
        assert not exact_dir.exists()
    finally:
        _close_fake_daemon(exact_listener, exact_server)
        shutil.rmtree(exact_dir, ignore_errors=True)


def test_parent_death_with_expired_deadline_does_not_connect_to_socket() -> None:
    socket_dir = _socket_dir()
    exits: list[int] = []
    connected = threading.Event()

    def record_connection(_connection: socket.socket) -> None:
        connected.set()

    listener, server = _fake_daemon(socket_dir, record_connection)
    try:
        on_parent_death(socket_dir, timeout_seconds=0, exit_process=exits.append)

        assert exits == [PARENT_DIED_EXIT]
        assert not connected.is_set()
        assert not socket_dir.exists()
    finally:
        _close_fake_daemon(listener, server)
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_main_passes_exit_process_when_lifeline_fires_while_daemon_runs() -> None:
    socket_dir = _socket_dir()
    holder_dir = _socket_dir()
    exits: list[int] = []
    connected = threading.Event()
    exit_called = threading.Event()

    def hold_until_exit(connection: socket.socket) -> None:
        _read_request(connection)
        connected.set()
        exit_called.wait(LOAD_SLACK_SECONDS)
        connection.sendall(b'{"id":"1","result":{"pid":1}}\n')

    listener, server = _fake_daemon(holder_dir, hold_until_exit)
    read_end, write_end = os.pipe()
    before = {thread.ident for thread in threading.enumerate()}

    def record_exit(code: int) -> None:
        exits.append(code)
        exit_called.set()

    def trigger_lifeline() -> None:
        if connected.wait(LOAD_SLACK_SECONDS):
            os.close(write_end)

    trigger = threading.Thread(target=trigger_lifeline, daemon=True)
    trigger.start()
    try:
        code = main(
            [
                str(read_end),
                str(socket_dir),
                "status",
                "--runtime-root",
                str(holder_dir / "runtime"),
                "--socket-path",
                str(holder_dir / SOCKET_NAME),
            ],
            exit_process=record_exit,
        )
        trigger.join(LOAD_SLACK_SECONDS)
        for thread in _new_lifeline_threads(before):
            thread.join(LOAD_SLACK_SECONDS)

        assert code == 0
        assert exits == [PARENT_DIED_EXIT]
        assert not socket_dir.exists()
    finally:
        exit_called.set()
        with contextlib.suppress(OSError):
            os.close(write_end)
        _close_fake_daemon(listener, server)
        shutil.rmtree(socket_dir, ignore_errors=True)
        shutil.rmtree(holder_dir, ignore_errors=True)


def test_main_refuses_a_socket_dir_it_did_not_make(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The refusal comes before the daemon starts, so a mistyped path never
    reaches a recursive delete and the daemon never binds outside a temp dir."""
    bystander = tmp_path / "bystander"
    bystander.mkdir()

    code = main([str(0), str(bystander), "status"], exit_process=lambda _code: None)

    assert code == 2
    assert bystander.is_dir()
    assert "not a harness socket directory" in capsys.readouterr().err
