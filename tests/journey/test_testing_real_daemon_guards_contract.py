"""The real-daemon harness's own refusals and cleanup failures.

Every case here produces a real condition with the filesystem or a real
process: a log path that is a directory, a daemon that cannot unlink its
socket, a runtime root whose state path became a file, a socket directory a
test cannot write, a peer on the socket that answers nothing or nonsense.
None of it fakes the daemon; the daemon is either the real one or absent.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import socket
import threading
from typing import Any

import pytest

from tests.support.platforms import skip_module_without_posix_harness, skip_when_root

skip_module_without_posix_harness()

from mcp_broker.testing.real_daemon import (
    LOG_TAIL_BYTES,
    SOCKET_MARKER,
    DaemonProcess,
    HarnessError,
    _clear_directory,
    _open_parent,
    _read_marker_at,
    _remove_entry,
    _unlink_missing_ok,
    _verify_directory_name,
    directory_identity,
    marker_names_directory,
    marker_names_socket,
    read_marker,
    socket_identity,
)

pytestmark = pytest.mark.journey

# An upper bound on a wait, never asserted: only so a hung run fails loudly.
WAIT_SECONDS = 20.0


def _pid(harness: DaemonProcess) -> int:
    assert harness.process is not None
    return harness.process.pid


def test_entering_a_harness_that_is_already_running_is_refused(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    harness.start()
    try:
        with pytest.raises(HarnessError, match="the daemon is already running"):
            harness.__enter__()
        # The refused enter must not have taken the running daemon with it.
        assert harness.call("broker/health")["result"]["pid"] == _pid(harness)
    finally:
        harness.close()


def test_a_closed_harness_refuses_to_start_again(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    harness.start()
    harness.close()

    with pytest.raises(HarnessError, match="a closed harness cannot be started again"):
        harness.start()

    assert harness.process is not None
    assert harness.process.poll() is not None


def test_a_start_that_cannot_spawn_closes_the_lifeline_it_opened(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    # A real filesystem condition: the log path is a directory, so opening it
    # for append fails before any process exists to watch the lifeline.
    harness.log_path.mkdir()
    try:
        with pytest.raises(IsADirectoryError):
            harness.start()
        # The write end must be closed here, because no daemon holds the read
        # end and a caller may drop the harness without closing it.
        assert harness._lifeline is None
        assert harness.running is False
    finally:
        harness.log_path.rmdir()
        harness.close()


def test_a_stop_the_daemon_acknowledges_then_fails_is_reported(tmp_path: Path) -> None:
    skip_when_root("root may unlink inside a directory it cannot write")
    harness = DaemonProcess(tmp_path)
    harness.start()
    # The daemon unlinks its own socket during cleanup; without write access
    # to the directory it answers the stop and then exits nonzero.
    os.chmod(harness.socket_dir, 0o500)
    try:
        with pytest.raises(HarnessError, match="acknowledged the stop and exited 1"):
            harness.stop()
    finally:
        os.chmod(harness.socket_dir, 0o700)
        harness.close()

    assert not harness.socket_dir.exists()


def test_close_records_a_lifeline_it_cannot_close_and_still_cleans_up(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(tmp_path)
    harness.start()
    harness.stop()
    harness._close_lifeline()
    # A descriptor closed elsewhere is a real condition; closing it again is
    # EBADF. The cleanup after it must still run.
    read_end, write_end = os.pipe()
    os.close(read_end)
    os.close(write_end)
    harness._lifeline = write_end

    with pytest.raises(OSError):
        harness.close()

    assert not harness.socket_dir.exists()


def test_close_records_a_reap_that_fails_and_still_removes_the_socket_dir(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    harness.process.kill()
    harness.process.wait(timeout=WAIT_SECONDS)
    # The reaper creates its state tree; a regular file where its state
    # directory belongs is a real condition that makes ensure() fail.
    shutil.rmtree(harness.runtime_root / "state", ignore_errors=True)
    (harness.runtime_root / "state").write_text("not a directory", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        harness.close()

    assert not harness.socket_dir.exists()


def test_a_socket_directory_that_cannot_be_removed_is_reported(tmp_path: Path) -> None:
    skip_when_root("root may delete inside a directory it cannot write")
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    harness.process.kill()
    harness.process.wait(timeout=WAIT_SECONDS)
    locked = harness.socket_dir / "locked"
    locked.mkdir()
    (locked / "keep.txt").write_text("kept", encoding="utf-8")
    os.chmod(locked, 0o500)
    try:
        with pytest.raises(HarnessError, match="socket directory could not be removed"):
            harness.close()
        assert harness.socket_dir.exists()
    finally:
        os.chmod(locked, 0o700)
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_a_socket_directory_already_gone_is_not_an_error(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    harness.process.kill()
    harness.process.wait(timeout=WAIT_SECONDS)
    shutil.rmtree(harness.socket_dir)

    harness.close()

    assert not harness.socket_dir.exists()


def test_a_socket_directory_that_cannot_be_read_is_reported(tmp_path: Path) -> None:
    # A regular file where the directory belongs makes the open fail with
    # ENOTDIR. Unlike a mode change, that holds for root too.
    harness = DaemonProcess(tmp_path)
    shutil.rmtree(harness.socket_dir)
    harness.socket_dir.write_text("not a directory", encoding="utf-8")
    try:
        with pytest.raises(HarnessError, match="socket directory could not be read"):
            harness._remove_socket_dir()
    finally:
        harness.socket_dir.unlink()


def test_a_socket_directory_that_vanishes_before_removal_is_not_an_error(
    tmp_path: Path,
) -> None:
    # Another process removed it, which is the outcome the removal wanted.
    harness = DaemonProcess(tmp_path)
    shutil.rmtree(harness.socket_dir)

    harness._remove_socket_dir()

    assert not harness.socket_dir.exists()


def test_a_marker_naming_another_harness_is_not_accepted(tmp_path: Path) -> None:
    """Every harness writes the same marker name, so the marker itself has to
    name the directory and the socket. A directory another harness made, put
    at this path, carries that harness's marker and must survive this one's
    close."""
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    harness.process.kill()
    harness.process.wait(timeout=WAIT_SECONDS)
    identity = directory_identity(harness.socket_dir)
    assert identity is not None
    (harness.socket_dir / SOCKET_MARKER).write_text(
        json.dumps(
            {
                "harness_pid": os.getpid(),
                "daemon_pid": None,
                "socket_path": str(harness.socket_dir / "other.sock"),
                "dir_dev": identity[0],
                "dir_ino": identity[1],
                "socket_dev": None,
                "socket_ino": None,
                "socket_mtime_ns": None,
            }
        ),
        encoding="utf-8",
    )
    (harness.socket_dir / "theirs.txt").write_text("theirs", encoding="utf-8")
    try:
        with pytest.raises(HarnessError, match="not the one this harness made"):
            harness.close()
        assert (harness.socket_dir / "theirs.txt").read_text(encoding="utf-8") == "theirs"
    finally:
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_a_marker_swapped_for_a_fifo_does_not_block_close(tmp_path: Path) -> None:
    """Reading the marker to EOF would block forever on a FIFO with no writer.
    The read is bounded and non-blocking, so close refuses and returns."""
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    harness.process.kill()
    harness.process.wait(timeout=WAIT_SECONDS)
    (harness.socket_dir / SOCKET_MARKER).unlink()
    os.mkfifo(harness.socket_dir / SOCKET_MARKER)
    try:
        with pytest.raises(HarnessError, match="not the one this harness made"):
            harness.close()
        assert harness.socket_dir.exists()
    finally:
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_a_marker_that_cannot_be_written_leaves_no_directory(tmp_path: Path) -> None:
    """The marker is written inside the constructor's guard, so a failure
    there does not leak the directory that was made for it."""

    class Unwritable(DaemonProcess):
        def _write_marker(self, *, daemon_pid: int | None = None) -> None:
            raise OSError("marker cannot be written")

    parent = tmp_path / "sockets"
    parent.mkdir()

    with pytest.raises(OSError, match="marker cannot be written"):
        Unwritable(tmp_path, socket_parent=parent)

    assert list(parent.iterdir()) == []


def test_close_does_not_stop_a_listener_that_replaced_the_daemon(
    tmp_path: Path,
) -> None:
    """A replacement listener at the socket path is a broker this harness did
    not start. Close must not send it a stop, and must still end its own."""
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    harness.socket_path.unlink()
    replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    replacement.bind(str(harness.socket_path))
    replacement.listen(1)
    replacement.setblocking(False)
    try:
        with pytest.raises(HarnessError, match="not the one this harness bound"):
            harness.close()

        assert harness.process.poll() is not None
        with pytest.raises(BlockingIOError):
            replacement.accept()
    finally:
        replacement.close()
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_deletion_clears_the_directory_it_proved_not_the_path_now_there(
    tmp_path: Path,
) -> None:
    """The delete runs through the descriptor that was checked. A directory
    swapped into the path after that check is neither cleared nor removed."""
    harness = DaemonProcess(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("kept", encoding="utf-8")
    parent_fd = _open_parent(harness.socket_dir)
    assert parent_fd is not None
    try:
        directory_fd = os.open(
            harness.socket_dir.name,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_fd,
        )
        try:
            info = os.fstat(directory_fd)
            marker = _read_marker_at(directory_fd)
            assert marker_names_directory(
                marker, (info.st_dev, info.st_ino), harness.socket_dir
            )
            moved = harness.socket_dir.with_name(harness.socket_dir.name + "-moved")
            os.rename(
                harness.socket_dir.name,
                moved.name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            os.symlink(victim, harness.socket_dir)
            try:
                _clear_directory(directory_fd)

                assert (victim / "keep.txt").read_text(encoding="utf-8") == "kept"
                assert os.listdir(directory_fd) == []
            finally:
                harness.socket_dir.unlink(missing_ok=True)
                shutil.rmtree(moved, ignore_errors=True)
        finally:
            os.close(directory_fd)
    finally:
        os.close(parent_fd)
        shutil.rmtree(victim, ignore_errors=True)


def test_the_log_tail_is_bounded(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    harness.log_path.write_bytes(b"x" * (LOG_TAIL_BYTES * 2))

    assert len(harness._log()) <= LOG_TAIL_BYTES

    shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_a_replaced_socket_directory_is_not_deleted(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    harness.process.kill()
    harness.process.wait(timeout=WAIT_SECONDS)
    # The directory the harness made carries its marker. Something else now
    # holds that path, and deleting it would take whatever it holds.
    shutil.rmtree(harness.socket_dir)
    harness.socket_dir.mkdir()
    (harness.socket_dir / "theirs.txt").write_text("theirs", encoding="utf-8")
    try:
        with pytest.raises(HarnessError, match="not the one this harness made"):
            harness.close()
        assert (harness.socket_dir / "theirs.txt").read_text(encoding="utf-8") == "theirs"
    finally:
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def _answer_with(harness: DaemonProcess, payload: bytes) -> bool:
    """Answer one connection on the harness's socket path with ``payload``."""

    def serve(peer: socket.socket) -> None:
        connection, _ = peer.accept()
        with connection:
            connection.recv(65536)
            if payload:
                connection.sendall(payload)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.bind(str(harness.socket_path))
        peer.listen(1)
        server = threading.Thread(target=serve, args=(peer,))
        server.start()
        try:
            answer: Any = harness._answers(timeout_seconds=WAIT_SECONDS)
        finally:
            server.join(WAIT_SECONDS)
    return answer


def test_readiness_reads_a_connection_closed_without_a_word_as_not_serving(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(tmp_path)
    try:
        assert _answer_with(harness, b"") is False
    finally:
        harness.close()


def test_readiness_reads_an_unparseable_answer_as_not_serving(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    try:
        assert _answer_with(harness, b"not json\n") is False
    finally:
        harness.close()


def test_the_log_tail_says_so_when_the_log_cannot_be_read(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    try:
        assert harness._log().startswith("(the daemon log could not be read")
    finally:
        # Nothing was started, but close removes the marked directory the
        # constructor made; leaving it would litter /tmp for every run.
        harness.close()


def test_a_marker_that_is_not_json_is_ignored(tmp_path: Path) -> None:
    """Bytes that do not decode are no marker: the directory is not accepted."""
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    harness.process.kill()
    harness.process.wait(timeout=WAIT_SECONDS)
    (harness.socket_dir / SOCKET_MARKER).write_bytes(b"\xff not json")
    try:
        with pytest.raises(HarnessError, match="not the one this harness made"):
            harness.close()
    finally:
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_a_marker_read_from_a_missing_directory_is_none(tmp_path: Path) -> None:
    assert read_marker(tmp_path / "gone") is None


def test_identity_helpers_refuse_what_is_not_a_real_directory_or_socket(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "gone"
    assert directory_identity(missing) is None
    assert socket_identity(missing) is None
    plain = tmp_path / "plain"
    plain.write_text("not a directory", encoding="utf-8")
    assert directory_identity(plain) is None
    plain_info = plain.lstat()
    assert socket_identity(plain) == (
        plain_info.st_dev,
        plain_info.st_ino,
        plain_info.st_mtime_ns,
    )
    link = tmp_path / "link"
    link.symlink_to(plain)
    assert directory_identity(link) is None
    assert socket_identity(link) is None


def test_a_missing_marker_names_nothing(tmp_path: Path) -> None:
    assert marker_names_socket(None, tmp_path / "broker.sock") is False


def test_a_parent_that_cannot_be_opened_has_no_descriptor(tmp_path: Path) -> None:
    assert _open_parent(tmp_path / "gone" / "socket") is None


def test_an_entry_removed_while_the_directory_is_cleared_is_not_an_error(
    tmp_path: Path,
) -> None:
    """The daemon unlinks its own socket while the launcher clears the
    directory, so an entry listed a moment ago can be gone. Removing a name
    that is no longer there is the removal's outcome, not a failure."""
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _remove_entry(directory_fd, "gone-already")
    finally:
        os.close(directory_fd)

    assert os.listdir(tmp_path) == []


def test_unlinking_a_name_that_is_already_gone_is_not_an_error(tmp_path: Path) -> None:
    """The daemon's own unlink can land between the launcher's listing and
    this one. The second removal of a name is a success, not a failure."""
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    (tmp_path / "stale.sock").write_text("", encoding="utf-8")
    try:
        _unlink_missing_ok(directory_fd, "stale.sock")
        _unlink_missing_ok(directory_fd, "stale.sock")
    finally:
        os.close(directory_fd)

    assert os.listdir(tmp_path) == []


def test_nested_directories_are_cleared_through_the_descriptor(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    nested = harness.socket_dir / "nested"
    nested.mkdir()
    (nested / "keep.txt").write_text("kept", encoding="utf-8")
    try:
        harness._remove_socket_dir()

        assert not harness.socket_dir.exists()
    finally:
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_writing_a_marker_for_a_directory_that_is_gone_is_refused(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(tmp_path)
    shutil.rmtree(harness.socket_dir)

    with pytest.raises(HarnessError, match="not the one this harness made"):
        harness._write_marker(daemon_pid=os.getpid())


def test_a_marker_naming_another_directory_makes_the_socket_foreign(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(tmp_path)
    marker = json.loads((harness.socket_dir / SOCKET_MARKER).read_text(encoding="utf-8"))
    marker["dir_ino"] += 1
    (harness.socket_dir / SOCKET_MARKER).write_text(json.dumps(marker), encoding="utf-8")
    try:
        assert harness._socket_state() == "foreign"
    finally:
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_removal_without_an_openable_parent_does_nothing(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    original = harness.socket_dir
    harness.socket_dir = tmp_path / "gone-parent" / original.name
    try:
        harness._remove_socket_dir()
    finally:
        harness.socket_dir = original
        harness.close()

    assert not (tmp_path / "gone-parent").exists()


def test_the_name_check_refuses_a_directory_other_than_the_one_cleared(
    tmp_path: Path,
) -> None:
    """POSIX has no rmdir by descriptor, so the name is checked once more. A
    directory that replaced it after the clear is not the one that goes."""
    proved = tmp_path / "mb-proved"
    proved.mkdir()
    other = tmp_path / "mb-other"
    other.mkdir()
    parent_fd = _open_parent(proved)
    assert parent_fd is not None
    try:
        with pytest.raises(HarnessError, match="not the one this harness made"):
            _verify_directory_name(
                parent_fd, other.name, directory_identity(proved), other
            )
        assert other.exists()
    finally:
        os.close(parent_fd)
        shutil.rmtree(proved, ignore_errors=True)
        shutil.rmtree(other, ignore_errors=True)


def test_direct_stop_refuses_a_foreign_replacement_listener(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path)
    harness.start()
    replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        harness.socket_path.unlink()
        replacement.bind(str(harness.socket_path))
        replacement.listen(1)
        replacement.setblocking(False)

        with pytest.raises(HarnessError, match="not the one this harness bound"):
            harness.stop()
        with pytest.raises(BlockingIOError):
            conn, _ = replacement.accept()
            conn.close()
    finally:
        replacement.close()
        with contextlib.suppress(HarnessError):
            harness.close()


def test_start_terminates_daemon_and_closes_lifeline_when_marker_write_fails(
    tmp_path: Path,
) -> None:
    skip_when_root("root may overwrite a read-only marker file")
    harness = DaemonProcess(tmp_path)
    marker_path = harness.socket_dir / SOCKET_MARKER
    os.chmod(marker_path, 0o400)
    try:
        with pytest.raises(PermissionError):
            harness.start()
        assert harness.process is not None
        assert harness.process.poll() is not None
        assert harness._lifeline is None
    finally:
        os.chmod(marker_path, 0o600)
        harness.close()


def test_directory_removal_helpers_refuse_non_int_descriptor() -> None:
    non_fd: Any = None
    with pytest.raises(TypeError, match="directory_fd must be an int"):
        _clear_directory(non_fd)
    with pytest.raises(TypeError, match="directory_fd must be an int"):
        _remove_entry(non_fd, "entry")
    with pytest.raises(TypeError, match="directory_fd must be an int"):
        _unlink_missing_ok(non_fd, "entry")
