"""Cleanup of the socket file a daemon bound, against real files and sockets.

The daemon removes the path only while it still names the file it bound. The
path can be replaced at any time by another broker, and the quarantine that
holds the bound file still has to be decided: this module drives each outcome
with real socket files. The restore step is called directly for the one
condition that cannot be produced from outside, a replacement installed
between the identity check and the rename.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
from types import FrameType

import pytest


pytestmark = pytest.mark.unit


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A directory short enough for an AF_UNIX path, removed afterwards."""
    directory = Path(tempfile.mkdtemp(prefix="mb-", dir="/tmp"))
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _daemon(root: Path, socket_path: Path):
    from mcp_broker.daemon import BrokerDaemon

    return BrokerDaemon(runtime_root=root / "runtime", socket_path=socket_path)


def _bind(socket_path: Path) -> socket.socket:
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(socket_path))
    server.listen()
    return server


def _identity(path: Path) -> tuple[int, int]:
    info = os.lstat(path)
    return (info.st_dev, info.st_ino)


def _stale_entries(directory: Path) -> list[str]:
    return sorted(
        entry.name for entry in directory.iterdir() if ".stale-" in entry.name
    )


def test_the_bound_socket_is_removed_and_no_quarantine_is_left(
    short_dir: Path,
) -> None:
    socket_path = short_dir / "broker.sock"
    server = _bind(socket_path)
    try:
        daemon = _daemon(short_dir, socket_path)
        daemon._socket_identity = _identity(socket_path)

        daemon._unlink_own_socket()

        assert not socket_path.exists()
        assert _stale_entries(short_dir) == []
    finally:
        server.close()


class _Unstoppable:
    """An upstream that will not stop, as a worker that ignores a kill can be."""

    def close(self) -> tuple[int, ...]:
        raise TimeoutError("upstream did not stop")


class _Recording:
    """An upstream that stops cleanly and records that it was asked."""

    def __init__(self, trace: Path) -> None:
        self._trace = trace

    def close(self) -> tuple[int, ...]:
        self._trace.write_text("stopped", encoding="utf-8")
        return ()


def test_a_failed_start_gives_the_lock_back(short_dir: Path) -> None:
    """A start that fails after taking the lock must release it.

    The lock is an flock only cleanup released, so a rollback that skipped it
    left the lock held by a daemon that never ran and the retry answered
    "already running" until the process died. Real files throughout: the first
    attempt fails because a directory sits where the status snapshot's file
    goes, and the second attempt runs once the directory is moved away.
    """
    socket_path = short_dir / "broker.sock"
    obstruction = short_dir / "runtime" / "state" / "broker-status.json"
    obstruction.mkdir(parents=True)
    first = _daemon(short_dir, socket_path)
    with pytest.raises(OSError):
        first.start()

    obstruction.rmdir()
    second = _daemon(short_dir, socket_path)
    second.start()
    try:
        assert socket_path.exists()
    finally:
        second.stop()

    assert not socket_path.exists()


def test_one_upstream_that_will_not_stop_does_not_skip_the_next(
    short_dir: Path,
) -> None:
    """Every registered upstream is asked to stop, whatever the one before did.

    The clients are removed from the registry before any of them is stopped,
    so a failure that ended the sweep would leave the ones after it running
    with nothing left that could ever stop them.
    """
    socket_path = short_dir / "broker.sock"
    daemon = _daemon(short_dir, socket_path)
    daemon.start()
    trace = short_dir / "second-stopped"
    daemon._stdio_upstreams["first"] = _Unstoppable()  # type: ignore[assignment]
    daemon._stdio_upstreams["second"] = _Recording(trace)  # type: ignore[assignment]

    daemon.stop()

    assert trace.read_text(encoding="utf-8") == "stopped"
    assert daemon._cleanup_done is True
    assert not socket_path.exists()


def test_a_daemon_still_closes_its_socket_when_an_upstream_will_not_stop(
    short_dir: Path,
) -> None:
    """Cleanup owns the socket: an upstream that raises must not keep it open.

    A leaked listener surfaces as an unraisable ResourceWarning at interpreter
    exit, after the failure that left it, and the whole test session then reads
    as an internal error instead of the failing test.
    """
    socket_path = short_dir / "broker.sock"
    daemon = _daemon(short_dir, socket_path)
    daemon.start()
    daemon._stdio_upstreams["stuck"] = _Unstoppable()  # type: ignore[assignment]

    daemon.stop()

    assert daemon._server is None
    assert daemon._cleanup_done is True
    assert not socket_path.exists()


def test_a_start_that_fails_after_binding_removes_its_socket(
    short_dir: Path,
) -> None:
    """A step after the bind can fail; the bound socket must not outlive it.

    The status snapshot's name is a directory here, so its write fails after
    the socket is listening. Without cleanup on that path, the listener is
    collected unclosed at interpreter exit and reads as an internal error.
    """
    socket_path = short_dir / "broker.sock"
    daemon = _daemon(short_dir, socket_path)
    (short_dir / "runtime" / "state" / "broker-status.json").mkdir(parents=True)

    with pytest.raises(OSError):
        daemon.start()

    # The identity is recorded right after bind(), so this proves the failure
    # came from the step after it: a bind that was itself refused would leave
    # this None and the assertions below would hold without a socket existing.
    assert daemon._socket_identity is not None
    assert daemon._server is None
    assert not socket_path.exists()


def test_rollback_after_a_refused_thread_start_still_closes_the_listener(
    short_dir: Path,
) -> None:
    """A thread the OS refused to start is joined by nobody, and must not stop it.

    `threading.Thread.join` on a thread that was never started raises, so a
    rollback that joins unconditionally ends there, leaving the listener open
    and the lock released: the socket file then outlives the daemon. The thread
    here is a real one that was simply never started, which is the state a
    refused start leaves behind.
    """
    socket_path = short_dir / "broker.sock"
    daemon = _daemon(short_dir, socket_path)
    server = _bind(socket_path)
    daemon._server = server
    daemon._socket_identity = _identity(socket_path)
    daemon._thread = threading.Thread(target=lambda: None)

    daemon._abandon_start()

    assert daemon._server is None
    # Clearing the attribute and unlinking the path both hold without closing the
    # listener, so ask the descriptor itself: -1 is what close() leaves behind.
    assert server.fileno() == -1
    assert not socket_path.exists()


def test_rollback_with_a_live_serve_thread_wakes_and_joins_it(
    short_dir: Path,
) -> None:
    """A rollback that encounters a running serve thread wakes and joins it
    before closing the listener and removing the socket."""
    socket_path = short_dir / "broker.sock"
    daemon = _daemon(short_dir, socket_path)
    daemon._paths.ensure()
    daemon._acquire_lock()
    daemon._listen_and_announce()
    serve_thread = threading.Thread(target=daemon._serve_loop, name="mcp-broker-daemon")
    serve_thread.start()
    daemon._thread = serve_thread

    daemon._abandon_start()

    assert not serve_thread.is_alive()
    assert daemon._server is None
    assert not socket_path.exists()


def test_a_file_already_at_the_stale_name_is_not_destroyed(short_dir: Path) -> None:
    """The quarantine name must be one this process made, not a name a file
    from an earlier run with the same pid may already hold."""
    socket_path = short_dir / "broker.sock"
    server = _bind(socket_path)
    try:
        daemon = _daemon(short_dir, socket_path)
        daemon._socket_identity = _identity(socket_path)
        earlier = socket_path.with_name(f"{socket_path.name}.stale-{os.getpid()}")
        earlier.write_text("an earlier run's record", encoding="utf-8")

        daemon._unlink_own_socket()

        assert not socket_path.exists()
        assert earlier.read_text(encoding="utf-8") == "an earlier run's record"
        assert _stale_entries(short_dir) == [earlier.name]
    finally:
        server.close()


def test_a_replacement_at_the_path_is_left_in_place(short_dir: Path) -> None:
    """A socket another broker bound after the one this daemon held belongs to
    that broker: cleanup touches neither its path nor its file.

    The original listener stays open until after the assertion. A closed socket
    frees its inode, and ext4 or overlayfs can hand that inode to the next file
    created in the directory, which would make the replacement carry the
    identity this daemon recorded and have it unlinked. Keeping the listener
    open pins the identity, so the replacement can never look like the
    daemon's own.
    """
    socket_path = short_dir / "broker.sock"
    original = _bind(socket_path)
    try:
        recorded = _identity(socket_path)
        socket_path.unlink()
        replacement = _bind(socket_path)
        try:
            replacement_identity = _identity(socket_path)
            assert replacement_identity != recorded, (
                "the replacement must not carry the identity of the socket "
                "this daemon bound"
            )
            daemon = _daemon(short_dir, socket_path)
            daemon._socket_identity = recorded

            daemon._unlink_own_socket()

            assert socket_path.exists()
            assert _identity(socket_path) == replacement_identity
            assert _stale_entries(short_dir) == []
        finally:
            replacement.close()
    finally:
        original.close()


def test_the_quarantine_never_moves_a_file_the_daemon_did_not_bind(
    short_dir: Path,
) -> None:
    """The identity check runs before the rename, so a file at the path that
    is not the one this daemon bound is never moved: the rename seam fails the
    test if the quarantine reaches it."""
    socket_path = short_dir / "broker.sock"
    other = short_dir / "another-file"
    server = _bind(socket_path)
    try:
        bound_identity = _identity(socket_path)
        other.write_text("not the daemon's socket", encoding="utf-8")
        daemon = _daemon(short_dir, socket_path)
        daemon._socket_identity = _identity(other)

        def rename(source: Path, destination: Path) -> None:
            pytest.fail("a file this daemon did not bind was moved to quarantine")

        assert daemon._quarantine_socket(rename=rename) is None

        assert _identity(socket_path) == bound_identity
        assert _stale_entries(short_dir) == []
    finally:
        server.close()


def test_a_displaced_file_goes_back_when_the_path_is_free(short_dir: Path) -> None:
    """The restore path, driven directly: a replacement installed between the
    identity check and the rename is quarantined and must be put back."""
    socket_path = short_dir / "broker.sock"
    quarantine = short_dir / "broker.sock.stale-test"
    quarantine.write_text("displaced", encoding="utf-8")
    daemon = _daemon(short_dir, socket_path)

    daemon._settle_quarantine(quarantine, (1, 2))

    assert socket_path.read_text(encoding="utf-8") == "displaced"
    assert not quarantine.exists()


def test_a_displaced_file_never_overwrites_a_new_file_at_the_path(
    short_dir: Path,
) -> None:
    """The restore must not repeat the overwrite race the quarantine removed:
    a file that took the path meanwhile keeps it, and the displaced file is
    left where it is rather than deleted."""
    socket_path = short_dir / "broker.sock"
    socket_path.write_text("the new owner", encoding="utf-8")
    quarantine = short_dir / "broker.sock.stale-test"
    quarantine.write_text("displaced", encoding="utf-8")
    daemon = _daemon(short_dir, socket_path)

    daemon._settle_quarantine(quarantine, (1, 2))

    assert socket_path.read_text(encoding="utf-8") == "the new owner"
    assert quarantine.read_text(encoding="utf-8") == "displaced"


def test_a_quarantine_file_gone_before_it_is_read_does_not_raise(
    short_dir: Path,
) -> None:
    """A reaper or an operator can remove the quarantine name between the
    rename and the read; shutdown cleanup must not fail on it."""
    daemon = _daemon(short_dir, short_dir / "broker.sock")

    daemon._settle_quarantine(short_dir / "broker.sock.stale-gone", (1, 2))


def test_the_bound_socket_read_returns_none_when_the_path_cannot_be_read(
    short_dir: Path,
) -> None:
    """A path that cannot be read at all leaves the identity unknown, and an
    unknown identity means cleanup unlinks nothing."""
    daemon = _daemon(short_dir, short_dir / "never-bound.sock")

    assert daemon._bound_socket() is None


def test_a_socket_path_gone_before_the_quarantine_is_not_an_error(
    short_dir: Path,
) -> None:
    """A path already removed by a reaper or an operator leaves nothing to
    quarantine, and shutdown cleanup carries on."""
    daemon = _daemon(short_dir, short_dir / "gone.sock")
    daemon._socket_identity = (1, 2)

    daemon._unlink_own_socket()

    assert _stale_entries(short_dir) == []


def test_a_socket_gone_between_the_check_and_the_rename_leaves_no_quarantine(
    short_dir: Path,
) -> None:
    """The window after the identity check is real: another process can remove
    the path first. The rename then fails with the kernel's own ENOENT and the
    quarantine file made for it is removed."""
    socket_path = short_dir / "broker.sock"
    server = _bind(socket_path)
    try:
        daemon = _daemon(short_dir, socket_path)
        daemon._socket_identity = _identity(socket_path)

        def vanish_then_rename(source: Path, destination: Path) -> None:
            # The concurrent removal, produced for real inside the window.
            os.unlink(source)
            os.rename(source, destination)

        assert daemon._quarantine_socket(rename=vanish_then_rename) is None
        assert _stale_entries(short_dir) == []
    finally:
        server.close()


def test_a_failed_rename_removes_the_quarantine_and_reraises(
    short_dir: Path,
) -> None:
    """A rename that fails for any other reason is not swallowed: the made
    quarantine file goes and the error reaches the caller."""
    socket_path = short_dir / "broker.sock"
    # A directory at the path makes the rename fail with the kernel's ENOTDIR
    # rather than the ENOENT the branch above handles.
    socket_path.mkdir()
    daemon = _daemon(short_dir, socket_path)
    daemon._socket_identity = _identity(socket_path)

    with pytest.raises(OSError):
        daemon._unlink_own_socket()

    assert _stale_entries(short_dir) == []


def test_socket_metadata_that_names_another_process_is_left_alone(
    short_dir: Path,
) -> None:
    """Metadata written by another daemon is not this process's to remove."""
    daemon = _daemon(short_dir, short_dir / "broker.sock")
    daemon._paths.ensure()
    metadata = daemon._paths.socket_owner_dir / f"{daemon.socket_path.name}.json"
    metadata.write_text(
        json.dumps({"pid": os.getpid() + 1, "owner": "mcp-broker"}),
        encoding="utf-8",
    )

    daemon._remove_socket_metadata()

    assert metadata.exists()


def test_malformed_or_missing_socket_metadata_is_left_alone(
    short_dir: Path,
) -> None:
    """Missing or corrupt socket metadata cannot be proven ours and does not raise."""
    daemon = _daemon(short_dir, short_dir / "broker.sock")
    daemon._paths.ensure()
    metadata = daemon._paths.socket_owner_dir / f"{daemon.socket_path.name}.json"

    daemon._remove_socket_metadata()

    metadata.write_text("{not json", encoding="utf-8")
    daemon._remove_socket_metadata()
    assert metadata.read_text(encoding="utf-8") == "{not json"


def test_record_stopped_skips_duplicate_log_when_already_logged(
    short_dir: Path,
) -> None:
    daemon = _daemon(short_dir, short_dir / "broker.sock")
    daemon._paths.ensure()
    daemon._stop_logged = True

    daemon._record_stopped()

    assert not daemon.log_path.exists()
    assert json.loads(daemon.status_snapshot_path.read_text(encoding="utf-8"))["status"] == "stopped"


def test_start_refuses_regular_file_or_live_socket_without_unlinking(
    short_dir: Path,
) -> None:
    from mcp_broker.daemon import BrokerDaemonError

    regular_path = short_dir / "regular.sock"
    regular_path.write_text("keep me", encoding="utf-8")
    daemon = _daemon(short_dir, regular_path)
    with pytest.raises(BrokerDaemonError, match="refusing to overwrite non-socket"):
        daemon.start()
    assert regular_path.read_text(encoding="utf-8") == "keep me"
    assert daemon._bound_socket() is None

    live_path = short_dir / "live.sock"
    live_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    live_listener.bind(str(live_path))
    live_listener.listen()
    try:
        daemon2 = _daemon(short_dir, live_path)
        with pytest.raises(BrokerDaemonError, match="already listening"):
            daemon2.start()
        assert live_path.exists()
    finally:
        live_listener.close()
        live_path.unlink(missing_ok=True)


def test_start_unlinks_stale_socket_and_records_resolved_socket_path(
    short_dir: Path,
) -> None:
    from mcp_broker.runtime_reaper import write_socket_metadata

    stale_path = short_dir / "stale.sock"
    stale_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale_sock.bind(str(stale_path))
    stale_sock.close()

    daemon = _daemon(short_dir, stale_path)
    daemon.start()
    try:
        assert stale_path.exists()
        assert daemon._socket_identity is not None
    finally:
        daemon.stop()

    # The same file, named relative to the directory the tests already run in.
    relative = Path(os.path.relpath(short_dir.resolve() / "rel.sock"))
    assert not relative.is_absolute()
    meta = write_socket_metadata(
        daemon._paths,
        socket_name="rel.sock",
        socket_path=relative,
        pid=os.getpid(),
        broker_pid=os.getpid(),
    )
    payload = json.loads(meta.read_text(encoding="utf-8"))
    assert payload["socket_path"] == str((short_dir / "rel.sock").resolve())


def test_wake_server_aborts_own_listener_when_path_is_replaced_by_another_listener(
    short_dir: Path,
) -> None:
    socket_path = short_dir / "swap.sock"
    daemon = _daemon(short_dir, socket_path)
    daemon.start()
    foreign_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    accepted = threading.Event()
    try:
        socket_path.unlink()
        foreign_listener.bind(str(socket_path))
        foreign_listener.listen()

        def accept_foreign() -> None:
            try:
                conn, _ = foreign_listener.accept()
                accepted.set()
                conn.close()
            except OSError:
                pass

        t = threading.Thread(target=accept_foreign, daemon=True)
        t.start()

        daemon.stop()
        assert not accepted.is_set()
        assert socket_path.exists()
    finally:
        foreign_listener.close()
        socket_path.unlink(missing_ok=True)


def test_a_probe_that_fails_without_a_refusal_leaves_the_socket_in_place(
    short_dir: Path,
) -> None:
    """Only a refused connection proves a socket stale. Any other failure
    leaves its owner unknown, so the file stays and the start is refused.

    The owner here is a live datagram socket: the kernel answers a stream
    probe with EPROTOTYPE, on macOS and Linux alike. A probe timeout takes the
    same branch but cannot be produced: a full accept queue answers an AF_UNIX
    connect at once, with ECONNREFUSED on macOS and EAGAIN on Linux.
    """
    from mcp_broker.daemon import BrokerDaemonError

    busy_path = short_dir / "busy.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as owner:
        owner.bind(str(busy_path))
        bound_identity = _identity(busy_path)
        daemon = _daemon(short_dir, busy_path)

        with pytest.raises(BrokerDaemonError, match="broker socket unavailable") as refused:
            daemon._remove_stale_socket_before_bind()

        assert isinstance(refused.value.__cause__, OSError)
        assert not isinstance(refused.value.__cause__, ConnectionRefusedError)
        assert _identity(busy_path) == bound_identity
        assert _stale_entries(short_dir) == []


def test_a_socket_that_vanishes_before_the_probe_connects_is_not_an_error(
    short_dir: Path,
) -> None:
    """Another process can remove the path after it is checked. The connect
    then fails with the kernel's own ENOENT, and nothing is left to clear."""
    stale_path = short_dir / "stale.sock"
    _bind(stale_path).close()
    daemon = _daemon(short_dir, stale_path)
    removed: list[Path] = []

    def remove_before_connect(_frame: FrameType, event: str, argument: object) -> None:
        # Runs as the probe enters connect(): the removal is real, and so is
        # the connect that follows it.
        if (
            event == "c_call"
            and getattr(argument, "__name__", "") == "connect"
            and isinstance(getattr(argument, "__self__", None), socket.socket)
        ):
            stale_path.unlink()
            removed.append(stale_path)

    previous_profile = sys.getprofile()
    sys.setprofile(remove_before_connect)
    try:
        daemon._remove_stale_socket_before_bind()
    finally:
        sys.setprofile(previous_profile)

    assert removed == [stale_path]
    assert not stale_path.exists()
    assert _stale_entries(short_dir) == []
