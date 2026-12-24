"""The daemon CLI, serving in this process, leaves cleanly on a real SIGTERM."""

from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import signal
import tempfile
import time

import pytest

from mcp_broker import daemon_cli
from mcp_broker.daemon import BrokerDaemon
from tests.support.gated_daemon import started

pytestmark = pytest.mark.journey


@pytest.fixture
def directory() -> Iterator[Path]:
    # A Unix socket path has a short length limit, so tmp_path is too deep.
    with tempfile.TemporaryDirectory(prefix="mb-cli-", dir="/tmp") as name:
        yield Path(name)


def test_sigterm_ends_a_serving_cli_with_a_clean_exit_and_a_stopped_daemon(
    directory: Path,
) -> None:
    # Never started: it only names the paths the served daemon writes.
    paths = BrokerDaemon(runtime_root=directory / "runtime", socket_path=directory / "broker.sock")
    unhandled: list[int] = []
    while_serving: list[object] = []

    def signal_once_serving() -> str:
        answered = "no health answer"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                daemon_cli._client_request(paths.socket_path, "broker/health")
            except OSError:
                time.sleep(0.02)
                continue
            answered = "health answered"
            while_serving.append(signal.getsignal(signal.SIGCHLD))
            break
        # Sent either way, so a daemon that never answered does not serve forever.
        os.kill(os.getpid(), signal.SIGTERM)
        return answered

    # Catches the signal if it lands outside the serve, instead of ending the run.
    previous = signal.signal(signal.SIGTERM, lambda number, _frame: unhandled.append(number))
    # Serving needs child statuses, so it undoes an inherited "ignore" for its own time.
    previous_children = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    sender, outcome = started(signal_once_serving)
    try:
        with pytest.raises(SystemExit) as left:
            daemon_cli.main(
                [
                    "serve",
                    "--runtime-root", str(paths.runtime_root),
                    "--socket-path", str(paths.socket_path),
                ]
            )
    finally:
        sender.join(timeout=20)
        signal.signal(signal.SIGTERM, previous)
        children_after = signal.signal(signal.SIGCHLD, previous_children)

    assert while_serving == [signal.SIG_DFL]
    assert children_after == signal.SIG_IGN
    assert left.value.code == 0
    assert outcome == ["health answered"]
    assert unhandled == []
    assert not paths.socket_path.exists()
    assert json.loads(paths.status_snapshot_path.read_text())["status"] == "stopped"
