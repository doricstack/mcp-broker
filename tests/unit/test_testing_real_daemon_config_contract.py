"""The real-daemon harness writes a config the broker's own loader accepts.

The config and the daemon's environment are plain values, so they are checked
here without starting anything. The daemon itself is driven in
``tests/journey/test_testing_real_daemon_contract.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

import mcp_broker
from mcp_broker.config import BrokerConfig
from mcp_broker.testing import real_daemon
from mcp_broker.testing.real_daemon import (
    DaemonProcess,
    broker_config,
    daemon_environment,
)

pytestmark = pytest.mark.unit

SOURCE_ROOT = str(Path(mcp_broker.__file__).resolve().parent.parent)
# The tree root the scripted upstream runs from: mutmut's own ``Config.get``
# reads ``./setup.cfg`` from the process cwd during import.
PROJECT_ROOT = str(Path(mcp_broker.__file__).resolve().parents[2])
CONFIG_MK = Path(__file__).resolve().parents[2] / "mk" / "config.mk"


def _loaded(tmp_path: Path, *, call_timeout_seconds: int) -> BrokerConfig:
    path = tmp_path / "broker.yaml"
    path.write_text(
        yaml.safe_dump(
            broker_config(
                runtime_root=tmp_path / "runtime",
                socket_path=tmp_path / "b.sock",
                call_timeout_seconds=call_timeout_seconds,
            )
        ),
        encoding="utf-8",
    )
    return BrokerConfig.from_file(path)


def test_the_config_is_one_profile_and_one_stdio_upstream(tmp_path: Path) -> None:
    assert broker_config(
        runtime_root=tmp_path / "runtime",
        socket_path=tmp_path / "b.sock",
        call_timeout_seconds=7,
    ) == {
        "runtime": {
            "root": str(tmp_path / "runtime"),
            "socket_path": str(tmp_path / "b.sock"),
        },
        "profiles": {"harness": {"max_tools": 50}},
        "upstreams": {
            "scripted": {
                "command": sys.executable,
                "args": ["-m", "mcp_broker.testing.upstream_script"],
                "working_dir": PROJECT_ROOT,
                "profiles": ["harness"],
                "health": {"call_timeout_seconds": 7},
            }
        },
    }


def test_the_broker_loader_reads_the_config_as_written(tmp_path: Path) -> None:
    config = _loaded(tmp_path, call_timeout_seconds=7)

    assert config.runtime.root == tmp_path / "runtime"
    assert config.runtime.socket_path == tmp_path / "b.sock"
    assert config.runtime.state_dir == tmp_path / "runtime" / "state"
    assert list(config.profiles) == ["harness"]
    assert config.profiles["harness"].max_tools == 50
    assert config.profiles["harness"].compact_tools_enabled is False
    assert list(config.upstreams) == ["scripted"]
    upstream = config.upstreams["scripted"]
    assert upstream.command == sys.executable
    assert upstream.args == ["-m", "mcp_broker.testing.upstream_script"]
    assert upstream.working_dir == Path(PROJECT_ROOT)
    assert (upstream.working_dir / "setup.cfg").is_file()
    assert upstream.mode == "shared"
    assert upstream.transport == "stdio"
    assert upstream.tool_prefix == "scripted"
    assert upstream.profiles == ("harness",)
    assert upstream.call_timeout_for_tool("hang") == 7


def test_the_call_timeout_reaches_the_upstream_health_policy(tmp_path: Path) -> None:
    assert _loaded(tmp_path, call_timeout_seconds=1).upstreams[
        "scripted"
    ].health.call_timeout_seconds == 1


def test_the_environment_puts_this_tree_on_an_empty_path() -> None:
    assert daemon_environment({}) == {"PYTHONPATH": SOURCE_ROOT}
    assert (Path(SOURCE_ROOT) / "mcp_broker" / "daemon.py").is_file()


def test_the_environment_puts_this_tree_ahead_of_an_inherited_path() -> None:
    environ = {"PYTHONPATH": "/elsewhere", "HOME": "/home/harness"}

    assert daemon_environment(environ) == {
        "PYTHONPATH": SOURCE_ROOT + os.pathsep + "/elsewhere",
        "HOME": "/home/harness",
    }
    assert environ == {"PYTHONPATH": "/elsewhere", "HOME": "/home/harness"}


def test_an_empty_inherited_path_adds_no_separator() -> None:
    assert daemon_environment({"PYTHONPATH": ""}) == {"PYTHONPATH": SOURCE_ROOT}


def test_every_harness_wait_fits_inside_the_per_test_timeout() -> None:
    """A frozen daemon must fail its test with the harness's message, which it
    cannot do if a wait outlasts the timeout pytest enforces."""
    match = re.search(r"^PYTEST_TIMEOUT\s*\?=\s*(\d+)\s*$", CONFIG_MK.read_text(), re.M)
    assert match is not None
    limit = int(match.group(1))

    assert real_daemon.READY_SECONDS <= limit / 2
    # close() of a frozen daemon: the stop's socket timeout, then SIGKILL.
    assert real_daemon.SOCKET_TIMEOUT_SECONDS + real_daemon.KILL_SECONDS < limit
    # A call the daemon itself times out still reaches the caller as an answer.
    assert real_daemon.SOCKET_TIMEOUT_SECONDS > real_daemon.CALL_TIMEOUT_SECONDS


def test_open_flags_include_nofollow_and_nonblock_when_available() -> None:
    if hasattr(os, "O_DIRECTORY"):
        assert real_daemon.OPEN_DIR_FLAGS == (
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
        )
        assert real_daemon.OPEN_MARKER_FLAGS == (
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )


def test_wait_bounded_enforces_positive_timeout_on_real_subprocess() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
    try:
        for bad in (0, -1.0, True, None):
            with pytest.raises(ValueError) as raised:
                real_daemon._wait_bounded(proc, bad)  # type: ignore[arg-type]
            assert str(raised.value) == "timeout must be a positive number"
        with pytest.raises(subprocess.TimeoutExpired):
            real_daemon._wait_bounded(proc, 0.02)
        assert real_daemon._wait_bounded(proc, 5.0) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_marker_and_identity_helpers_reject_missing_and_mismatched_fields(
    tmp_path: Path,
) -> None:
    sock_dir = tmp_path / "mb-unit"
    sock_dir.mkdir()
    sock_file = sock_dir / real_daemon.SOCKET_NAME
    sock_file.write_bytes(b"")
    info = sock_file.lstat()
    dir_id = real_daemon.directory_identity(sock_dir)
    assert dir_id == (sock_dir.lstat().st_dev, sock_dir.lstat().st_ino)
    assert real_daemon.directory_identity(sock_file) is None
    assert real_daemon.directory_identity(tmp_path / "missing") is None

    sym = tmp_path / "mb-link"
    sym.symlink_to(sock_dir)
    assert real_daemon.directory_identity(sym) is None
    assert real_daemon.socket_identity(sym) is None
    assert real_daemon.socket_identity(tmp_path / "missing-sock") is None

    marker = {
        "socket_path": str(sock_file),
        "dir_dev": dir_id[0],
        "dir_ino": dir_id[1],
        "socket_dev": info.st_dev,
        "socket_ino": info.st_ino,
        "socket_mtime_ns": info.st_mtime_ns,
    }
    assert real_daemon.marker_names_directory(marker, dir_id, sock_dir) is True
    assert real_daemon.marker_names_directory(None, dir_id, sock_dir) is False
    assert real_daemon.marker_names_directory(marker, None, sock_dir) is False
    assert real_daemon.marker_names_directory({**marker, "socket_path": "/other"}, dir_id, sock_dir) is False
    assert real_daemon.marker_names_directory({**marker, "dir_ino": dir_id[1] + 1}, dir_id, sock_dir) is False

    assert real_daemon.marker_names_socket(marker, sock_file) is True
    assert real_daemon.marker_names_socket(None, sock_file) is False
    for field in ("socket_dev", "socket_ino", "socket_mtime_ns"):
        missing = dict(marker)
        missing[field] = None
        assert real_daemon.marker_names_socket(missing, sock_file) is False
        bumped = dict(marker)
        bumped[field] = int(marker[field]) + 1
        assert real_daemon.marker_names_socket(bumped, sock_file) is False

    (sock_dir / real_daemon.SOCKET_MARKER).write_text(json.dumps(marker), encoding="utf-8")
    assert real_daemon.read_marker(sock_dir) == marker
    assert real_daemon.read_marker(sym) is None
    assert real_daemon.read_marker(tmp_path / "missing") is None
    (sock_dir / real_daemon.SOCKET_MARKER).write_text("[1, 2]", encoding="utf-8")
    assert real_daemon.read_marker(sock_dir) is None
    (sock_dir / real_daemon.SOCKET_MARKER).write_bytes(b"\xff\xfe")
    assert real_daemon.read_marker(sock_dir) is None


def test_directory_fd_helpers_reject_non_int_descriptors(tmp_path: Path) -> None:
    for fn, args in (
        (real_daemon._unlink_missing_ok, (None, "a")),
        (real_daemon._remove_entry, (None, "a")),
        (real_daemon._clear_directory, (None,)),
    ):
        with pytest.raises(TypeError) as raised:
            fn(*args)  # type: ignore[misc]
        assert str(raised.value) == "directory_fd must be an int"


def test_daemon_log_reads_exact_tail_handles_bad_utf8_and_missing_file(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(tmp_path)
    try:
        missing = harness._log()
        assert missing.startswith("(the daemon log could not be read: ")
        assert missing.endswith(")")

        harness.log_path.write_bytes(b"a")
        assert harness._log() == "a"

        harness.log_path.write_bytes(b"ok\xffend")
        assert harness._log() == "ok\ufffdend"

        tail = b"B" * real_daemon.LOG_TAIL_BYTES
        harness.log_path.write_bytes(b"A" * 128 + tail)
        assert harness._log() == tail.decode()
    finally:
        harness.close()
