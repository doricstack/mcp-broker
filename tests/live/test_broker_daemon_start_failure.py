"""A start that cannot finish leaves nothing behind for a stop() nobody calls."""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import tempfile

import pytest

from mcp_broker.daemon import BrokerDaemon
from mcp_broker.runtime_reaper import RuntimePaths

pytestmark = pytest.mark.live


def _socket_owner_file(daemon: BrokerDaemon) -> Path:
    paths = RuntimePaths.from_root(daemon.runtime_root)
    return paths.socket_owner_dir / f"{daemon.socket_path.name}.json"


# Each file start() writes once its socket is listening.
WRITTEN_AFTER_BINDING: dict[str, Callable[[BrokerDaemon], Path]] = {
    "socket-owner-file": _socket_owner_file,
    "log": lambda daemon: daemon.log_path,
    "status-snapshot": lambda daemon: daemon.status_snapshot_path,
}


def _open_descriptors() -> set[str]:
    return set(os.listdir("/dev/fd"))


def _parent_is_a_file(directory: Path) -> Path:
    (directory / "taken").write_text("", encoding="utf-8")
    return directory / "taken" / "broker.sock"


# Each way start() can fail between taking the lock and listening.
UNUSABLE_SOCKET_PATHS: dict[str, Callable[[Path], Path]] = {
    "parent-is-a-file": _parent_is_a_file,
    "path-too-long": lambda directory: directory / ("x" * 120),
}


@pytest.mark.parametrize("unusable", UNUSABLE_SOCKET_PATHS)
def test_a_start_that_fails_before_listening_releases_what_it_took(unusable: str) -> None:
    with tempfile.TemporaryDirectory(prefix="mb-start-", dir="/tmp") as directory:
        runtime_root = Path(directory) / "runtime"
        socket_path = UNUSABLE_SOCKET_PATHS[unusable](Path(directory))
        failed = BrokerDaemon(runtime_root=runtime_root, socket_path=socket_path)
        open_before = _open_descriptors()

        with pytest.raises(OSError):
            failed.start()

        assert _open_descriptors() == open_before
        successor = BrokerDaemon(
            runtime_root=runtime_root, socket_path=Path(directory) / "broker.sock"
        )
        successor.start()
        successor.stop()


@pytest.mark.parametrize("blocked", WRITTEN_AFTER_BINDING)
def test_a_start_that_fails_after_binding_releases_what_it_took(blocked: str) -> None:
    # A Unix socket path has a short length limit, so tmp_path is too deep.
    with tempfile.TemporaryDirectory(prefix="mb-start-", dir="/tmp") as directory:
        runtime_root = Path(directory) / "runtime"
        socket_path = Path(directory) / "broker.sock"
        failed = BrokerDaemon(runtime_root=runtime_root, socket_path=socket_path)
        obstacle = WRITTEN_AFTER_BINDING[blocked](failed)
        # A directory where a file belongs makes that one write fail.
        obstacle.mkdir(parents=True)
        open_before = _open_descriptors()

        with pytest.raises(OSError) as raised:
            failed.start()

        assert str(obstacle) in str(raised.value)
        assert _open_descriptors() == open_before
        assert not socket_path.exists()
        assert not _socket_owner_file(failed).is_file()

        obstacle.rmdir()
        successor = BrokerDaemon(runtime_root=runtime_root, socket_path=socket_path)
        successor.start()
        successor.stop()
