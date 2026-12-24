"""The real-daemon harness when its daemon, its caller or its input goes wrong.

Each case drives ``python -m mcp_broker.daemon serve`` through ``DaemonProcess``:
a socket removed from under a running daemon, a stop that reaches a daemon
whose socket path is gone, a daemon frozen with SIGSTOP, a test process
SIGKILLed while its daemon runs, a directory that does not exist,
and request bodies the daemon must refuse with a JSON-RPC error rather than a
closed connection. Every leftover process a failing run could leave is killed
in ``finally``, so a red run does not leak into the next one.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from tests.support.platforms import skip_module_without_posix_harness

skip_module_without_posix_harness()

from mcp_broker.client import ClientShimError
from mcp_broker.testing.real_daemon import DaemonProcess, daemon_environment

pytestmark = pytest.mark.journey

PROTOCOL_VERSION = "2025-11-25"
# An upper bound on a process's exit, never asserted: only there so a starved
# scheduler cannot hang the test.
LOAD_SLACK_SECONDS = 20.0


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


def _started_at(pid: int) -> str | None:
    """When the process that holds ``pid`` started, or None if nothing does.

    The kernel reuses a freed pid, so a pid alone does not name a process a
    second later. The start time is what tells this run's daemon from whatever
    inherited its number.
    """
    result = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    started = result.stdout.strip()
    return started or None


def _read_line(stream: Any, timeout: float) -> bytes:
    """One line from ``stream``, or nothing once ``timeout`` passes."""
    result: list[bytes] = []
    reader = threading.Thread(target=lambda: result.append(stream.readline()))
    reader.daemon = True
    reader.start()
    reader.join(timeout)
    return result[0] if result else b""


def _kill_leftovers(identities: dict[int, str | None]) -> None:
    """SIGKILL the processes whose start time still matches what was recorded.

    A check followed by a signal is two operations, and the kernel can hand the
    pid to another process between them. Where the platform has a pidfd it is
    opened first: it names the process the check read, and the signal goes
    through it to that same process, not to whatever the number means later.
    Elsewhere, such as macOS, the check and the signal stay two calls; the
    second-granularity start time narrows that window and cannot close it.
    """
    for pid, started in identities.items():
        if started is None or _started_at(pid) != started:
            continue
        pidfd_open = getattr(os, "pidfd_open", None)
        # The signal half of the pidfd API lives in ``signal``.
        pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
        if pidfd_open is None or pidfd_send_signal is None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            continue
        try:
            descriptor = pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            # The pidfd pins the process; only its start time decides the signal.
            if _started_at(pid) == started:
                pidfd_send_signal(descriptor, signal.SIGKILL)
        finally:
            os.close(descriptor)


@pytest.fixture
def daemon(tmp_path: Path) -> Iterator[DaemonProcess]:
    with DaemonProcess(tmp_path) as harness:
        harness.call("initialize", {"protocolVersion": PROTOCOL_VERSION})
        yield harness


def test_close_ends_the_daemon_and_removes_its_directory_when_stop_fails(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    pid = harness.process.pid
    started = _started_at(pid)
    try:
        harness.socket_path.unlink()

        with pytest.raises(ClientShimError, match="broker socket unavailable"):
            harness.close()

        assert harness.process.poll() is not None
        assert not _alive(pid)
        assert not harness.socket_dir.exists()
    finally:
        _kill_leftovers({pid: started})
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_close_twice_is_a_no_op_the_second_time(tmp_path: Path) -> None:
    with DaemonProcess(tmp_path) as harness:
        pass

    assert not harness.socket_dir.exists()
    # Something else may hold that path by now; the second close must not take
    # it. A test that only saw the path absent would pass without the guard.
    harness.socket_dir.mkdir()
    (harness.socket_dir / "keep.txt").write_text("kept", encoding="utf-8")
    try:
        harness.close()
        assert (harness.socket_dir / "keep.txt").exists()
    finally:
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


def test_a_frozen_daemon_fails_a_call_within_the_socket_timeout_and_close_kills_it(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(tmp_path, socket_timeout_seconds=0.5)
    harness.start()
    assert harness.process is not None
    pid = harness.process.pid
    started = _started_at(pid)
    try:
        os.kill(pid, signal.SIGSTOP)
        raised: list[BaseException] = []

        def call() -> None:
            try:
                harness.call("broker/health")
            except BaseException as exc:  # recorded, then asserted below
                raised.append(exc)

        caller = threading.Thread(target=call)
        caller.start()
        caller.join(LOAD_SLACK_SECONDS)
        assert not caller.is_alive(), "the call to a frozen daemon never returned"
        assert len(raised) == 1
        assert isinstance(raised[0], ClientShimError)
        assert "did not answer within 0.5 seconds" in str(raised[0])

        with pytest.raises(ClientShimError, match="did not answer within 0.5 seconds"):
            harness.close()

        assert harness.process.returncode == -signal.SIGKILL
        assert not harness.socket_dir.exists()
    finally:
        _kill_leftovers({pid: started})
        shutil.rmtree(harness.socket_dir, ignore_errors=True)


PARENT = """
import json, sys, time
from pathlib import Path
from mcp_broker.testing.real_daemon import DaemonProcess

harness = DaemonProcess(Path(sys.argv[1]))
harness.start()
harness.call("initialize", {"protocolVersion": sys.argv[2]})
harness.call("tools/call", {"name": "scripted.echo", "arguments": {"message": "warm"}})
upstream = harness.call("broker/health")["result"]["upstreams"]["scripted"]["pid"]
print(json.dumps({
    "daemon": harness.process.pid,
    "upstream": upstream,
    "socket_dir": str(harness.socket_dir),
    "runtime_root": str(harness.runtime_root),
}), flush=True)
time.sleep(600)
"""


def _daemon_log(runtime_root: Path) -> list[dict[str, Any]]:
    lines = (runtime_root / "logs" / "broker.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_a_sigkilled_test_process_takes_its_daemon_upstream_and_socket_dir_with_it(
    tmp_path: Path,
) -> None:
    parent = subprocess.Popen(
        [sys.executable, "-c", PARENT, str(tmp_path), PROTOCOL_VERSION],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=daemon_environment(os.environ),
    )
    owned: dict[str, Any] = {}
    identities: dict[int, str | None] = {}
    try:
        assert parent.stdout is not None
        # Bounded: a parent that never prints its line must reach the cleanup
        # below rather than hang here with its daemon still running. It is
        # killed first, so the failure message's own wait has nothing to wait
        # for: a sleeping parent would otherwise spend the test's whole budget.
        line = _read_line(parent.stdout, LOAD_SLACK_SECONDS)
        if not line:
            parent.kill()
            assert False, parent.communicate(timeout=LOAD_SLACK_SECONDS)[1].decode()
        owned = json.loads(line)
        for key in ("daemon", "upstream"):
            if key in owned:
                identities[int(owned[key])] = _started_at(int(owned[key]))
        assert _alive(owned["daemon"])
        assert _alive(owned["upstream"])

        parent.kill()
        parent.wait(LOAD_SLACK_SECONDS)

        _wait_until(lambda: not _alive(owned["daemon"]))
        _wait_until(lambda: not _alive(owned["upstream"]))
        _wait_until(lambda: not Path(owned["socket_dir"]).exists())
        # The stop went through the socket and the daemon ran its own cleanup;
        # the os._exit fallback ends it without writing this line.
        stopped = [
            record
            for record in _daemon_log(Path(owned["runtime_root"]))
            if record["event"] == "daemon.stopped"
        ]
        assert [record["pid"] for record in stopped] == [owned["daemon"]]
    finally:
        parent.kill()
        parent.communicate(timeout=LOAD_SLACK_SECONDS)
        _kill_leftovers(identities)
        if "socket_dir" in owned:
            shutil.rmtree(owned["socket_dir"], ignore_errors=True)


def test_a_stop_reaching_a_daemon_whose_socket_path_is_gone_still_ends_it(
    tmp_path: Path,
) -> None:
    """With its path gone the daemon cannot wake its own ``accept`` by
    connecting, so its cleanup has to: on Linux ``close()`` alone leaves the
    serve thread blocked there and the process alive.

    The health call after the stop connection is accepted is what puts the
    serve thread back in ``accept`` before the stop arrives. Without it the
    stop can land first, the serve loop sees the stop flag and never blocks,
    and the test passes whatever the cleanup does.

    The thread that logs ``daemon.stopped`` tells a woken ``accept`` from
    one left to the daemon's five-second join: the serve thread stops the
    daemon once its ``accept`` returns, and the main thread only when the
    join gave up on it.
    """
    harness = DaemonProcess(tmp_path)
    harness.start()
    assert harness.process is not None
    pid = harness.process.pid
    started = _started_at(pid)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(LOAD_SLACK_SECONDS)
            connection.connect(str(harness.socket_path))
            assert harness.call("broker/health")["result"]["pid"] == pid
            # The reply is written before the serve thread loops back into
            # accept. Without a moment here a fast stop lands in that loop,
            # which passes even when nothing can wake a blocked accept.
            time.sleep(0.1)
            harness.socket_path.unlink()
            connection.sendall(b'{"id":"stop","method":"broker/stop"}\n')
            answer = b""
            while chunk := connection.recv(65536):
                answer += chunk

        assert json.loads(answer)["result"]["stopping"] is True
        assert harness.process.wait(LOAD_SLACK_SECONDS) == 0
        stopped = [
            record
            for record in _daemon_log(harness.runtime_root)
            if record["event"] == "daemon.stopped"
        ]
        assert [record["thread"] for record in stopped] == ["mcp-broker-daemon"]
    finally:
        _kill_leftovers({pid: started})
        harness.close()


def test_a_missing_directory_is_refused_and_leaves_no_socket_dir(tmp_path: Path) -> None:
    parent = tmp_path / "sockets"
    parent.mkdir()

    with pytest.raises(FileNotFoundError):
        DaemonProcess(tmp_path / "missing", socket_parent=parent)

    assert list(parent.iterdir()) == []


def _raw(harness: DaemonProcess, body: bytes) -> dict[str, Any]:
    return json.loads(harness.client.forward_payload(body))


def test_a_body_that_is_not_utf8_answers_a_parse_error(daemon: DaemonProcess) -> None:
    answer = _raw(daemon, b'{"jsonrpc":"2.0","id":1,"method":"\xff\xfe"}\n')

    assert answer == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": "Parse error"},
    }
    assert daemon.call("broker/health")["result"]["pid"] == daemon.process.pid


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"[1, 2]\n", "json-rpc batches are not supported"),
        (b"42\n", "json-rpc payload must be an object"),
        (b'"tools/list"\n', "json-rpc payload must be an object"),
    ],
    ids=["array", "number", "string"],
)
def test_a_payload_that_is_not_an_object_answers_invalid_request(
    daemon: DaemonProcess, body: bytes, message: str
) -> None:
    answer = _raw(daemon, body)

    assert answer == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": message},
    }
    assert daemon.call("broker/health")["result"]["pid"] == daemon.process.pid


def test_a_method_that_is_not_a_string_answers_method_is_required(
    daemon: DaemonProcess,
) -> None:
    answer = _raw(daemon, b'{"jsonrpc":"2.0","id":7,"method":["tools/list"]}\n')

    assert answer == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": "method is required"},
    }
