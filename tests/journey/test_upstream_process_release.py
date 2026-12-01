"""An upstream start or stop that fails leaves no process or pipe behind."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from functools import partial
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import IO, BinaryIO, cast

import pytest

from mcp_broker.config import UpstreamConfig
from mcp_broker.runtime_reaper import RuntimePaths
from mcp_broker.upstream_process import (
    UpstreamProcessRegistry,
    UpstreamProcessSupervisor,
    _drain_pipe,
    run_all,
)
from mcp_broker.upstream_stdio import (
    StdioUpstreamError,
    StdioUpstreamProcess,
    UpstreamEventLogger,
)
from tests.support.refused_resources import no_new_threads, processes_started

pytestmark = pytest.mark.journey

# An upstream that stays up until its input closes or it is signalled.
WAITING_UPSTREAM = "import sys; sys.stdin.read()"
# A supervisor gives its process no input, so this one waits on the clock.
SLEEPING_UPSTREAM = "import time; time.sleep(60)"
# One that only SIGKILL ends, and that says once it has armed itself.
STUBBORN_UPSTREAM = """
import signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", flush=True)
time.sleep(60)
"""


def _upstream(name: str = "worker", source: str = WAITING_UPSTREAM) -> UpstreamConfig:
    return UpstreamConfig(
        name=name, command=sys.executable, args=["-c", source], mode="shared", tool_prefix=name
    )


def _pipes(process: subprocess.Popen[bytes]) -> list[IO[bytes]]:
    return [pipe for pipe in (process.stdin, process.stdout, process.stderr) if pipe is not None]


def _assert_ended(process: subprocess.Popen[bytes]) -> None:
    process.wait(timeout=5)
    assert [pipe.closed for pipe in _pipes(process)] == [True] * len(_pipes(process))


def _end(process: subprocess.Popen[bytes]) -> None:
    """Test cleanup: end whatever a failing assertion left running."""
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def _running(
    tmp_path: Path,
    *,
    source: str = WAITING_UPSTREAM,
    event_logger: UpstreamEventLogger | None = None,
) -> tuple[StdioUpstreamProcess, subprocess.Popen[bytes]]:
    client = StdioUpstreamProcess(
        _upstream(source=source),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=RuntimePaths.from_root(tmp_path / "runtime"),
        event_logger=event_logger,
    )
    client.ensure_running()
    assert client._process is not None
    return client, client._process


@pytest.mark.parametrize("failure", ["process-record", "stderr-thread"])
def test_a_start_that_fails_after_spawning_ends_the_process(
    tmp_path: Path, failure: str
) -> None:
    paths = RuntimePaths.from_root(tmp_path / "runtime")
    refused_threads: Callable[[], AbstractContextManager[None]] = nullcontext
    if failure == "process-record":
        # A file where the record directory belongs makes writing the record fail.
        paths.upstream_pid_dir.parent.mkdir(parents=True)
        paths.upstream_pid_dir.write_text("", encoding="utf-8")
    else:
        refused_threads = no_new_threads
    spawned: list[subprocess.Popen[bytes]] = []

    def keep_the_process(_event: str, _name: str, _fields: dict[str, object]) -> None:
        if client._process is not None:
            spawned.append(client._process)

    client = StdioUpstreamProcess(
        _upstream(),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=paths,
        event_logger=keep_the_process,
    )
    with refused_threads(), pytest.raises(StdioUpstreamError) as raised:
        client.ensure_running()

    # The reason the start failed is reported, whatever the rollback then hits.
    expected = FileExistsError if failure == "process-record" else RuntimeError
    assert type(raised.value.__cause__) is expected
    assert spawned
    try:
        _assert_ended(spawned[0])
        assert client.status == "configured"
    finally:
        _end(spawned[0])


def test_a_stop_whose_event_log_fails_still_ends_the_process(tmp_path: Path) -> None:
    def refuse_kill_events(event: str, _upstream_name: str, _fields: dict[str, object]) -> None:
        if event == "upstream.kill":
            raise RuntimeError("event log refused")

    client, process = _running(tmp_path, source=STUBBORN_UPSTREAM, event_logger=refuse_kill_events)
    try:
        assert process.stdout is not None
        assert process.stdout.readline() == b"ready\n"

        with pytest.raises(RuntimeError, match="event log refused"):
            client.stop()

        # The stop collected the leader itself, after the kill it still sent.
        assert process.returncode == -signal.SIGKILL
        _assert_ended(process)
        assert client.status == "configured"
    finally:
        _end(process)


def test_a_stop_that_cannot_remove_its_record_still_closes_every_pipe(tmp_path: Path) -> None:
    client, process = _running(tmp_path)
    record = client._process_metadata_path
    assert record is not None
    record.unlink()
    record.mkdir()
    try:
        with pytest.raises(OSError) as raised:
            client.stop()

        assert str(record) in str(raised.value)
        _assert_ended(process)
        assert client._stderr_drainer is None
    finally:
        _end(process)


def test_a_stop_that_cannot_list_processes_asks_the_kernel_about_the_group(
    tmp_path: Path,
) -> None:
    client, process = _running(tmp_path)
    record = client._process_metadata_path
    assert record is not None
    search_path = os.environ["PATH"]
    # With no ps to run, only the kernel can say the process group is gone.
    os.environ["PATH"] = str(tmp_path / "no-commands")
    try:
        assert client.stop() == ()

        _assert_ended(process)
        assert client.status == "configured"
        # A record kept for an empty group would only pile up beside later ones.
        assert not record.exists()
    finally:
        os.environ["PATH"] = search_path
        _end(process)


def test_a_dead_upstream_with_unsent_input_is_stopped_cleanly(tmp_path: Path) -> None:
    client, process = _running(tmp_path, source="pass")
    try:
        process.wait(timeout=5)
        assert process.stdin is not None
        process.stdin.write(b"never delivered")

        assert client.stop() == ()

        _assert_ended(process)
    finally:
        _end(process)


def _supervisor(tmp_path: Path) -> UpstreamProcessSupervisor:
    return UpstreamProcessSupervisor(
        upstream=_upstream(source=SLEEPING_UPSTREAM), runtime_state_dir=tmp_path / "state"
    )


def _block_state_snapshot(supervisor: UpstreamProcessSupervisor) -> None:
    supervisor.state_snapshot_path.unlink()
    supervisor.state_snapshot_path.mkdir()


def test_a_supervisor_start_whose_ready_check_raises_stops_the_process(tmp_path: Path) -> None:
    supervisor = _supervisor(tmp_path)
    spawned: list[subprocess.Popen[bytes]] = []

    def broken_check() -> bool:
        assert supervisor._process is not None
        spawned.append(supervisor._process)
        raise ValueError("ready check broke")

    try:
        with pytest.raises(ValueError, match="ready check broke"):
            supervisor.start(ready_check=broken_check)

        spawned[0].wait(timeout=5)
        assert supervisor.status == "stopped"
    finally:
        supervisor.stop()


def test_a_supervisor_start_without_drain_threads_ends_the_process(tmp_path: Path) -> None:
    supervisor = _supervisor(tmp_path)
    with processes_started() as spawned:
        try:
            with no_new_threads():
                with pytest.raises(RuntimeError, match="can't start new thread"):
                    supervisor.start()

            _assert_ended(spawned[0])
            assert supervisor.status == "stopped"
        finally:
            for process in spawned:
                _end(process)


def test_a_supervisor_stop_that_cannot_record_still_kills_the_process(tmp_path: Path) -> None:
    supervisor = _supervisor(tmp_path)
    supervisor.start()
    process = supervisor._process
    assert process is not None
    _block_state_snapshot(supervisor)
    try:
        with pytest.raises(OSError):
            supervisor.stop()

        assert process.wait(timeout=5) == -signal.SIGKILL
    finally:
        supervisor.state_snapshot_path.rmdir()
        supervisor.stop()


def test_stop_all_goes_on_past_a_supervisor_that_fails(tmp_path: Path) -> None:
    registry = UpstreamProcessRegistry(runtime_state_dir=tmp_path / "state")
    first = registry.get_or_start(_upstream("alpha", SLEEPING_UPSTREAM), session_id=None)
    second = registry.get_or_start(_upstream("beta", SLEEPING_UPSTREAM), session_id=None)
    _block_state_snapshot(first)
    try:
        with pytest.raises(OSError) as raised:
            registry.stop_all()

        assert str(first.state_snapshot_path) in str(raised.value)
        assert second.status == "stopped"
    finally:
        first.state_snapshot_path.rmdir()
        first.stop()
        second.stop()


def test_every_release_step_runs_and_the_first_failure_is_raised() -> None:
    ran: list[str] = []

    def failing(name: str) -> None:
        ran.append(name)
        raise OSError(name)

    with pytest.raises(OSError, match="first"):
        run_all(
            [partial(failing, "first"), partial(ran.append, "middle"), partial(failing, "last")]
        )

    assert ran == ["first", "middle", "last"]


def test_a_drain_whose_log_cannot_be_opened_closes_its_pipe(tmp_path: Path) -> None:
    (tmp_path / "taken").write_text("", encoding="utf-8")
    read_end, write_end = os.pipe()
    os.close(write_end)
    pipe = cast(BinaryIO, os.fdopen(read_end, "rb"))
    with pipe:
        with pytest.raises(OSError):
            _drain_pipe(pipe, tmp_path / "taken" / "stdout.log")

        assert pipe.closed
