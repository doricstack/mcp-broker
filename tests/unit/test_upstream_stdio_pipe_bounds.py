"""No use of an upstream's stdin or stdout may block a call or a stop without end."""

from __future__ import annotations

import io
import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mcp_broker.config import UpstreamConfig
from mcp_broker.stdio_pipes import send_bytes
from mcp_broker.upstream_stdio import (
    StdioUpstreamError,
    StdioUpstreamProcess,
    StdioUpstreamTimeout,
)


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]

# Far more than any pipe buffer holds.
LARGE = "x" * (4 * 1024 * 1024)

# Keeps the upstream's stdin open from outside its session, and never reads it.
_HOLDER = """
import pathlib, sys, time
release = pathlib.Path(sys.argv[1])
pathlib.Path(sys.argv[2]).write_text("holding")
deadline = time.monotonic() + 30
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
"""

_LEADER = """
import subprocess, sys, time
subprocess.Popen(
    [sys.executable, "-c", sys.argv[1], sys.argv[2], sys.argv[3]],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
time.sleep(30)
"""


def _appears(path: Path) -> bool:
    deadline = time.monotonic() + 10
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return path.exists()


@contextmanager
def _deaf_upstream(tmp_path: Path) -> Iterator[StdioUpstreamProcess]:
    """A running upstream whose stdin nobody reads, even once it is stopped."""
    release = tmp_path / "release"
    holding = tmp_path / "holding"
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="fake",
            command=sys.executable,
            args=["-c", _LEADER, _HOLDER, str(release), str(holding)],
        ),
        runtime_state_dir=tmp_path / "state",
    )
    try:
        client._start()
        assert _appears(holding)
        yield client
    finally:
        release.write_text("go", encoding="utf-8")
        client.stop()


def _call(client: StdioUpstreamProcess, timeout_seconds: int, errors: list[Exception]) -> None:
    try:
        client.call_tool("fake.echo", {"blob": LARGE}, timeout_seconds=timeout_seconds)
    except Exception as exc:
        errors.append(exc)


def test_a_call_to_an_upstream_that_stops_reading_times_out(tmp_path: Path) -> None:
    errors: list[Exception] = []
    with _deaf_upstream(tmp_path) as client:
        caller = threading.Thread(target=_call, args=(client, 1, errors), daemon=True)
        caller.start()
        caller.join(timeout=15)

        assert not caller.is_alive()
        assert [type(error) for error in errors] == [StdioUpstreamTimeout]
        assert str(errors[0]) == "upstream timed out: fake"
        assert client.pid is None


def test_stop_returns_while_a_call_is_still_writing_to_a_held_stdin(tmp_path: Path) -> None:
    errors: list[Exception] = []
    with _deaf_upstream(tmp_path) as client:
        process = client._process
        assert process is not None
        caller = threading.Thread(target=_call, args=(client, 3, errors), daemon=True)
        stopper = threading.Thread(target=client.stop, daemon=True)
        caller.start()
        time.sleep(0.5)
        assert caller.is_alive()
        stopper.start()
        stopper.join(timeout=10)

        assert not stopper.is_alive()
        assert process.stdin is not None and process.stdin.closed
        caller.join(timeout=10)
        assert not caller.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], StdioUpstreamError)


def test_stop_waits_for_a_pipe_use_in_progress_before_closing(tmp_path: Path) -> None:
    with _deaf_upstream(tmp_path) as client:
        process = client._process
        assert process is not None
        assert process.stdin is not None and process.stdout is not None
        stopper = threading.Thread(target=client.stop, daemon=True)
        with client._pipe_lock:
            stopper.start()
            stopper.join(timeout=1)

            assert stopper.is_alive()
            assert process.stdin.closed is False
            assert process.stdout.closed is False
        stopper.join(timeout=10)

        assert not stopper.is_alive()
        assert process.stdin.closed is True
        assert process.stdout.closed is True


def test_reading_a_stdout_that_was_closed_reports_the_upstream(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    closed = io.BytesIO()
    closed.close()
    read_end, write_end = os.pipe()
    os.close(write_end)
    gone: Any = os.fdopen(read_end, "rb")
    gone.close()

    for stdout in (closed, gone):
        with pytest.raises(StdioUpstreamError, match="upstream stdout closed: fake"):
            client._read_stdout_line(stdout, deadline=time.monotonic() + 1)


def test_send_bytes_writes_everything_a_slow_reader_takes() -> None:
    read_end, write_end = os.pipe()
    received: list[bytes] = []

    def read_all() -> None:
        with os.fdopen(read_end, "rb") as reader:
            received.append(reader.read())

    reader_thread = threading.Thread(target=read_all, daemon=True)
    reader_thread.start()
    payload = LARGE.encode()
    with os.fdopen(write_end, "wb") as stream:
        send_bytes(stream, payload, deadline=time.monotonic() + 30, lock=threading.Lock())
    reader_thread.join(timeout=10)

    assert received == [payload]


def test_send_bytes_gives_up_at_its_deadline_on_a_full_pipe() -> None:
    read_end, write_end = os.pipe()
    try:
        with os.fdopen(write_end, "wb") as stream:
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                send_bytes(stream, LARGE.encode(), deadline=started + 0.3, lock=threading.Lock())

            assert 0.3 <= time.monotonic() - started < 5
    finally:
        os.close(read_end)
