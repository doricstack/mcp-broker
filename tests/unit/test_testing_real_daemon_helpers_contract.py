"""Direct unit contracts for real_daemon helper guards, errors, and teardown."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

from tests.support.platforms import skip_module_without_posix_harness

skip_module_without_posix_harness()

from mcp_broker.client import ClientShimError
from mcp_broker.runtime_reaper import boot_identity, process_start_time
from mcp_broker.testing import real_daemon
from mcp_broker.testing.real_daemon import DaemonProcess, HarnessError

pytestmark = pytest.mark.unit


def _start_unix_listener(
    socket_path: Path, handler
) -> tuple[socket.socket, threading.Thread]:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    listener.listen(1)

    def serve() -> None:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        with conn:
            handler(conn)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener, thread


def _close_unix_listener(listener: socket.socket, thread: threading.Thread) -> None:
    with contextlib.suppress(OSError):
        listener.shutdown(socket.SHUT_RDWR)
    listener.close()
    thread.join(5.0)


def test_open_parent_refuses_regular_file_parent(tmp_path: Path) -> None:
    regular = tmp_path / "not-a-dir"
    regular.write_text("file", encoding="utf-8")

    assert real_daemon._open_parent(regular / "child") is None
    assert (
        real_daemon.marker_names_socket(
            {"socket_dev": 1, "socket_ino": 2, "socket_mtime_ns": 3},
            tmp_path / "missing-socket",
        )
        is False
    )


def test_remove_entry_unlinks_symlink_to_directory_without_touching_target(
    tmp_path: Path,
) -> None:
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    kept = target_dir / "keep.txt"
    kept.write_text("safe", encoding="utf-8")
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "link").symlink_to(target_dir)

    fd = os.open(work_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        real_daemon._remove_entry(fd, "link")
    finally:
        os.close(fd)

    assert not (work_dir / "link").exists()
    assert not (work_dir / "link").is_symlink()
    assert kept.read_text(encoding="utf-8") == "safe"


def test_verify_directory_name_rejects_symlink_file_and_non_path(
    tmp_path: Path,
) -> None:
    real_dir = tmp_path / "mb-real"
    real_dir.mkdir()
    info = real_dir.lstat()
    identity = (info.st_dev, info.st_ino)
    link_path = tmp_path / "mb-link"
    link_path.symlink_to(real_dir)
    plain = tmp_path / "mb-file"
    plain.write_text("plain", encoding="utf-8")

    parent_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(TypeError) as bad_type:
            real_daemon._verify_directory_name(parent_fd, "mb-real", identity, None)  # type: ignore[arg-type]
        assert str(bad_type.value) == "socket_dir must be a Path"

        with pytest.raises(HarnessError) as sym_err:
            real_daemon._verify_directory_name(parent_fd, "mb-link", identity, link_path)
        assert str(sym_err.value) == (
            f"the socket directory is not the one this harness made: {link_path}"
        )

        with pytest.raises(HarnessError) as file_err:
            real_daemon._verify_directory_name(parent_fd, "mb-file", identity, plain)
        assert str(file_err.value) == (
            f"the socket directory is not the one this harness made: {plain}"
        )
    finally:
        os.close(parent_fd)


def test_ready_remaining_handles_exact_and_live_deadlines() -> None:
    assert real_daemon._ready_remaining(10.0, now=10.0) is None
    assert real_daemon._ready_remaining(10.0, now=10.1) is None
    assert real_daemon._ready_remaining(10.5, now=10.0) == pytest.approx(0.5)
    live = real_daemon._ready_remaining(time.monotonic() + 5.0)
    assert live is not None and 0 < live <= 5.0


def _dir(base: Path, name: str) -> Path:
    path = base / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_init_uses_socket_parent_writes_harness_pid_and_starts_unclosed(
    tmp_path: Path,
) -> None:
    custom_parent = _dir(tmp_path, "sockets")
    harness = DaemonProcess(_dir(tmp_path, "work"), socket_parent=custom_parent)
    try:
        assert harness.socket_dir.parent == custom_parent
        assert harness._closed is False
        marker = real_daemon.read_marker(harness.socket_dir)
        assert marker is not None
        assert marker["harness_pid"] == os.getpid()
    finally:
        harness.close()


def test_enter_start_and_remove_socket_dir_exact_error_messages(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(_dir(tmp_path, "run"), ready_seconds=10.0)
    with harness:
        with pytest.raises(HarnessError) as reenter:
            harness.__enter__()
        assert str(reenter.value) == "the daemon is already running"

    with pytest.raises(HarnessError) as closed_start:
        harness.start()
    assert str(closed_start.value) == "a closed harness cannot be started again"

    foreign = DaemonProcess(_dir(tmp_path, "foreign"))
    try:
        (foreign.socket_dir / real_daemon.SOCKET_MARKER).write_text("{}", encoding="utf-8")
        with pytest.raises(HarnessError) as mismatch:
            foreign._remove_socket_dir()
        assert str(mismatch.value) == (
            f"the socket directory is not the one this harness made: {foreign.socket_dir}"
        )
    finally:
        shutil.rmtree(foreign.socket_dir, ignore_errors=True)


def test_failed_start_records_daemon_pid_and_kills_live_child_on_marker_error(
    tmp_path: Path,
) -> None:
    bad_cfg = DaemonProcess(_dir(tmp_path, "bad-cfg"), ready_seconds=0.5)
    try:
        bad_cfg.config_path.write_text("not: [valid", encoding="utf-8")
        with pytest.raises(HarnessError):
            bad_cfg.start()
        assert bad_cfg.process is not None
        marker = real_daemon.read_marker(bad_cfg.socket_dir)
        assert marker is not None
        assert marker["daemon_pid"] == bad_cfg.process.pid
    finally:
        bad_cfg.close()

    dir_marker = DaemonProcess(_dir(tmp_path, "dir-marker"), ready_seconds=5.0)
    marker_path = dir_marker.socket_dir / real_daemon.SOCKET_MARKER
    try:
        marker_path.unlink()
        marker_path.mkdir()
        with pytest.raises(IsADirectoryError):
            dir_marker.start()
        assert dir_marker.process is not None
        assert dir_marker.process.poll() is not None
    finally:
        shutil.rmtree(dir_marker.socket_dir, ignore_errors=True)


def test_socket_state_and_stop_report_exact_gone_owned_and_foreign_states(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(_dir(tmp_path, "states"))
    try:
        harness.start()
        assert harness._socket_state() == "owned"
        harness.socket_path.unlink()
        assert harness._socket_state() == "gone"
        with pytest.raises(ClientShimError) as gone_err:
            harness.stop()
        assert str(gone_err.value) == (
            f"broker socket unavailable (gone before stop): {harness.socket_path}"
        )

        (harness.socket_dir / real_daemon.SOCKET_MARKER).write_text("{}", encoding="utf-8")
        assert harness._socket_state() == "foreign"
        with pytest.raises(HarnessError) as foreign_err:
            harness.stop()
        assert str(foreign_err.value) == (
            f"the socket path is not the one this harness bound: {harness.socket_path}"
        )
    finally:
        if harness.process is not None and harness.process.poll() is None:
            harness.process.kill()
            harness.process.wait(timeout=5.0)
        harness._close_lifeline()
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_answers_validates_timeout_honors_short_timeout_and_rejects_bad_replies(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(_dir(tmp_path, "answers"), socket_timeout_seconds=12.0)
    dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    harness.process = dummy
    try:
        for bad in (None, 0, -1.0, True):
            with pytest.raises(ValueError) as bad_err:
                harness._answers(timeout_seconds=bad)  # type: ignore[arg-type]
            assert str(bad_err.value) == "timeout_seconds must be a positive number"

        release = threading.Event()
        listener, thread = _start_unix_listener(
            harness.socket_path, lambda _conn: release.wait(5.0)
        )
        try:
            started = time.monotonic()
            assert harness._answers(timeout_seconds=0.2) is False
            assert time.monotonic() - started < 1.5
        finally:
            release.set()
            _close_unix_listener(listener, thread)
            harness.socket_path.unlink(missing_ok=True)

        listener2, thread2 = _start_unix_listener(
            harness.socket_path,
            lambda conn: (
                conn.recv(4096),
                conn.sendall(json.dumps({"result": {"pid": dummy.pid + 1}}).encode() + b"\n"),
            ),
        )
        try:
            assert harness._answers(timeout_seconds=1.0) is False
        finally:
            _close_unix_listener(listener2, thread2)
            harness.socket_path.unlink(missing_ok=True)

        listener3, thread3 = _start_unix_listener(
            harness.socket_path,
            lambda conn: (
                conn.recv(4096),
                conn.sendall(b'{"result":"not-a-dict"}\n'),
            ),
        )
        try:
            assert harness._answers(timeout_seconds=1.0) is False
        finally:
            _close_unix_listener(listener3, thread3)
            harness.socket_path.unlink(missing_ok=True)
    finally:
        dummy.kill()
        dummy.wait(timeout=5.0)
        harness.process = None
        harness.close()


def test_close_joins_multiple_killed_and_unproven_orphans_with_comma_space(
    tmp_path: Path,
) -> None:
    killed_harness = DaemonProcess(_dir(tmp_path, "killed"))
    upstreams_dir = killed_harness.runtime_root / "run" / "upstreams"
    upstreams_dir.mkdir(parents=True, exist_ok=True)
    procs: list[subprocess.Popen[bytes]] = []
    try:
        for name in ("alpha", "beta"):
            marker = f"mcp-broker-test-{name}-{os.getpid()}"
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)", marker],
                start_new_session=True,
                env={**os.environ, "MCP_BROKER_UPSTREAM_MARKER": marker},
            )
            procs.append(proc)
            record = {
                "broker_pid": 999_998,
                "boot_id": boot_identity(),
                "marker": marker,
                "name": name,
                "owner": "mcp-broker",
                "pid": proc.pid,
                "process_group_id": os.getpgid(proc.pid),
                "start_time": process_start_time(proc.pid),
            }
            (upstreams_dir / f"{name}.json").write_text(
                json.dumps(record), encoding="utf-8"
            )
        with pytest.raises(HarnessError) as killed_err:
            killed_harness.close()
        assert str(killed_err.value) == (
            "upstreams outlived the daemon and were killed: alpha, beta"
        )
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)

    unproven_harness = DaemonProcess(_dir(tmp_path, "unproven"))
    unproven_dir = unproven_harness.runtime_root / "run" / "upstreams"
    unproven_dir.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        for name in ("ghost1", "ghost2"):
            record = {
                "broker_pid": 999_998,
                "boot_id": boot_identity(),
                "marker": f"a-mark-nobody-shows-{name}",
                "name": name,
                "owner": "mcp-broker",
                "pid": holder.pid,
                "process_group_id": os.getpgid(holder.pid),
                "start_time": process_start_time(holder.pid),
            }
            (unproven_dir / f"{name}.json").write_text(
                json.dumps(record), encoding="utf-8"
            )
        with pytest.raises(HarnessError) as unproven_err:
            unproven_harness.close()
        assert str(unproven_err.value) == (
            "upstreams outlived the daemon and could not be identified: ghost1, ghost2"
        )
    finally:
        holder.kill()
        holder.wait(timeout=5.0)
