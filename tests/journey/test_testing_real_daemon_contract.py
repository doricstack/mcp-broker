"""Journeys through the real broker daemon over its real socket.

Every daemon here is ``python -m mcp_broker.daemon serve`` reading a config
file, and its one upstream is ``upstream_script`` spawned over stdio. Every
answer asserted is the one the daemon gives; failures come from the upstream's
own tools and from a real SIGKILL, never from a stand-in for the daemon.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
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

import mcp_broker
from mcp_broker.client import ClientShimError
from mcp_broker.config import BrokerConfig
from mcp_broker.runtime_reaper import boot_identity, process_start_time
from mcp_broker.testing import upstream_script
from mcp_broker.testing.real_daemon import HarnessError, DaemonProcess

pytestmark = pytest.mark.journey

PROTOCOL_VERSION = "2025-11-25"
# The client-side request size the non-ASCII measurement names. It is under the
# broker's DEFAULT_SOCKET_MAX_REQUEST_BYTES; re-encoded for the upstream, the
# same body is about three times it.
CLIENT_REQUEST_BYTES = 10 * 1024 * 1024
# An upper bound on a process's exit or a log line's arrival, never asserted:
# only there so a starved scheduler cannot hang the test.
LOAD_SLACK_SECONDS = 20.0
HANG_CALL = (
    b'{"jsonrpc":"2.0","id":"hang","method":"tools/call",'
    b'"params":{"name":"scripted.hang","arguments":{}}}\n'
)


@pytest.fixture
def daemon(tmp_path: Path) -> Iterator[DaemonProcess]:
    with DaemonProcess(tmp_path) as harness:
        _initialize(harness)
        yield harness


def _initialize(harness: DaemonProcess) -> dict[str, Any]:
    return harness.call("initialize", {"protocolVersion": PROTOCOL_VERSION})


def _call(harness: DaemonProcess, name: str, **arguments: Any) -> dict[str, Any]:
    return harness.call("tools/call", {"name": f"scripted.{name}", "arguments": arguments})


def _upstream(harness: DaemonProcess) -> dict[str, Any]:
    return harness.call("broker/health")["result"]["upstreams"]["scripted"]


def _recorded_calls(harness: DaemonProcess) -> list[str]:
    if not harness.requests_log.exists():
        return []
    records = [json.loads(line) for line in harness.requests_log.read_text().splitlines()]
    return [
        record["params"]["name"] for record in records if record["method"] == "tools/call"
    ]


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


def _hang_in_flight(harness: DaemonProcess) -> tuple[threading.Thread, list[bytes]]:
    """Send ``hang`` from a thread and return once the upstream has received it."""
    answers: list[bytes] = []
    thread = threading.Thread(
        target=lambda: answers.append(harness.client.forward_payload(HANG_CALL))
    )
    thread.start()
    _wait_until(lambda: "hang" in _recorded_calls(harness))
    return thread, answers


def test_tools_list_is_refused_until_initialize_then_answered(tmp_path: Path) -> None:
    with DaemonProcess(tmp_path) as harness:
        refused = harness.call("tools/list")
        initialized = _initialize(harness)

    assert refused == {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {"code": -32002, "message": "Server not initialized"},
    }
    assert initialized["id"] == 1
    assert initialized["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert initialized["result"]["serverInfo"] == {
        "name": "mcp-broker",
        "version": mcp_broker.__version__,
    }


def test_tools_list_shows_the_upstream_catalog_under_its_prefix(daemon: DaemonProcess) -> None:
    tools = daemon.call("tools/list")["result"]["tools"]

    assert [tool["name"] for tool in tools] == [
        "scripted.echo",
        "scripted.big",
        "scripted.hang",
        "scripted.crash",
        "scripted.garbage",
    ]
    assert tools == [
        dict(tool, name=f"scripted.{tool['name']}") for tool in upstream_script.TOOLS
    ]


def test_echo_round_trips_and_the_upstream_records_the_call(daemon: DaemonProcess) -> None:
    answer = daemon.call(
        "tools/call",
        {"name": "scripted.echo", "arguments": {"message": "through the daemon"}},
        request_id="echo-1",
    )

    assert answer == {
        "jsonrpc": "2.0",
        "id": "echo-1",
        "result": {"content": [{"type": "text", "text": "through the daemon"}]},
    }
    assert _recorded_calls(daemon) == ["echo"]
    assert daemon.process is not None
    assert daemon.call("broker/health")["result"]["pid"] == daemon.process.pid


def test_big_returns_a_hundred_thousand_characters_over_the_socket(
    daemon: DaemonProcess,
) -> None:
    answer = _call(daemon, "big")

    assert answer["result"]["content"] == [
        {"type": "text", "text": upstream_script.filler(100_000)}
    ]
    assert len(answer["result"]["content"][0]["text"]) == 100_000


def test_hang_hits_the_daemon_timeout_and_the_hung_upstream_is_killed(
    tmp_path: Path,
) -> None:
    with DaemonProcess(tmp_path, call_timeout_seconds=1) as harness:
        _initialize(harness)
        _call(harness, "echo", message="warm")
        hung_pid = _upstream(harness)["pid"]
        answer = _call(harness, "hang")
        after = _upstream(harness)
        recovered = _call(harness, "echo", message="again")
        fresh_pid = _upstream(harness)["pid"]

    assert answer == {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {"code": -32000, "message": "upstream timed out: scripted"},
    }
    assert not _alive(hung_pid)
    assert after["state"] == "configured"
    assert after["pid"] is None
    assert after["last_error"] == "upstream timed out: scripted"
    assert recovered["result"]["content"][0]["text"] == "again"
    assert fresh_pid != hung_pid


def test_crash_answers_exited_without_response_and_the_next_call_restarts(
    daemon: DaemonProcess,
) -> None:
    _call(daemon, "echo", message="warm")
    crashed_pid = _upstream(daemon)["pid"]

    answer = _call(daemon, "crash", code=3)
    recovered = _call(daemon, "echo", message="again")

    assert answer == {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {"code": -32000, "message": "upstream exited without response: scripted"},
    }
    assert not _alive(crashed_pid)
    assert recovered["result"]["content"][0]["text"] == "again"
    recovered_health = _upstream(daemon)
    assert recovered_health["pid"] != crashed_pid
    assert recovered_health["restarts"] == 1
    assert _recorded_calls(daemon) == ["echo", "crash", "echo"]


def test_garbage_answers_with_the_decoder_error_and_the_upstream_keeps_serving(
    daemon: DaemonProcess,
) -> None:
    _call(daemon, "echo", message="warm")
    pid = _upstream(daemon)["pid"]

    answer = _call(daemon, "garbage")
    health = daemon.call("broker/health")["result"]
    recovered = _call(daemon, "echo", message="again")

    # The daemon forwards the JSON decoder's own message: no upstream name and
    # no error code beyond -32000 reach the caller.
    assert answer == {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {"code": -32000, "message": "Expecting value: line 1 column 1 (char 0)"},
    }
    assert health["status"] == "degraded"
    assert health["upstreams"]["scripted"]["state"] == "running"
    assert health["upstreams"]["scripted"]["pid"] == pid
    assert health["upstreams"]["scripted"]["last_error"] == (
        "Expecting value: line 1 column 1 (char 0)"
    )
    assert recovered["result"]["content"][0]["text"] == "again"


def test_stop_exits_zero_and_leaves_no_socket_or_upstream(tmp_path: Path) -> None:
    with DaemonProcess(tmp_path) as harness:
        _initialize(harness)
        _call(harness, "echo", message="warm")
        upstream_pid = _upstream(harness)["pid"]

        answer = harness.stop()

        assert answer == {
            "id": "stop",
            "result": {
                "stopping": True,
                "stopped_upstreams": ["scripted"],
                "remaining_broker_processes": [],
            },
        }
        assert harness.process is not None
        assert harness.process.returncode == 0
        assert not harness.running
        assert not harness.socket_path.exists()
        assert not _alive(upstream_pid)

    assert not harness.socket_dir.exists()


def test_sigkill_mid_call_closes_without_an_answer_and_a_restart_serves(
    tmp_path: Path,
) -> None:
    with DaemonProcess(tmp_path, call_timeout_seconds=60) as harness:
        _initialize(harness)
        _call(harness, "echo", message="warm")
        hung_pid = _upstream(harness)["pid"]
        thread, answers = _hang_in_flight(harness)

        report = harness.kill()
        thread.join(LOAD_SLACK_SECONDS)

        assert answers == [b""]
        assert harness.process is not None
        assert harness.process.returncode == -signal.SIGKILL
        assert report.killed_orphans == ("scripted",)
        _wait_until(lambda: not _alive(hung_pid))
        assert harness.socket_path.exists()
        with pytest.raises(ClientShimError, match="broker socket unavailable"):
            harness.call("broker/health")

        harness.start()

        assert harness.call("tools/list")["error"]["code"] == -32002
        _initialize(harness)
        assert _call(harness, "echo", message="after restart")["result"]["content"] == [
            {"type": "text", "text": "after restart"}
        ]
        assert _upstream(harness)["pid"] != hung_pid
        assert harness.call("broker/health")["result"]["socket_path"] == str(
            harness.socket_path
        )

    assert not harness.socket_dir.exists()


def test_kill_of_an_idle_daemon_leaves_the_socket_and_close_removes_it(
    tmp_path: Path,
) -> None:
    with DaemonProcess(tmp_path) as harness:
        report = harness.kill()

        assert report.killed_orphans == ()
        assert harness.socket_path.exists()

    assert not harness.socket_dir.exists()


def test_close_raises_when_an_upstream_outlived_a_daemon_killed_elsewhere(
    tmp_path: Path,
) -> None:
    with pytest.raises(
        HarnessError, match=r"^upstreams outlived the daemon and were killed: scripted$"
    ):
        with DaemonProcess(tmp_path, call_timeout_seconds=60) as harness:
            _initialize(harness)
            _call(harness, "echo", message="warm")
            hung_pid = _upstream(harness)["pid"]
            thread, _answers = _hang_in_flight(harness)
            assert harness.process is not None
            os.kill(harness.process.pid, signal.SIGKILL)
            harness.process.wait(LOAD_SLACK_SECONDS)
            thread.join(LOAD_SLACK_SECONDS)

    _wait_until(lambda: not _alive(hung_pid))
    assert not harness.socket_dir.exists()


def test_close_fails_when_the_reap_cannot_identify_a_live_group(
    tmp_path: Path,
) -> None:
    """An upstream that outlived its daemon must fail close even when the
    reaper refuses to signal it: a group it cannot identify is not proof that
    nothing was left behind."""
    stray = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        with pytest.raises(
            HarnessError,
            match=r"^upstreams outlived the daemon and could not be identified: ghost$",
        ):
            with DaemonProcess(tmp_path) as harness:
                _initialize(harness)
                # A record whose marker no member of the live group shows is
                # one the reaper refuses to signal and reports as unproven.
                record_dir = harness.runtime_root / "run" / "upstreams"
                record_dir.mkdir(parents=True, exist_ok=True)
                (record_dir / "ghost.json").write_text(
                    json.dumps(
                        {
                            "broker_pid": 999_998,
                            "boot_id": boot_identity(),
                            "marker": "a-mark-nobody-shows",
                            "name": "ghost",
                            "owner": "mcp-broker",
                            "pid": stray.pid,
                            "process_group_id": os.getpgid(stray.pid),
                            "start_time": process_start_time(stray.pid),
                        }
                    ),
                    encoding="utf-8",
                )

        assert stray.poll() is None, "a group the reaper refused is left alone"
        assert not harness.socket_dir.exists()
    finally:
        if stray.poll() is None:
            os.killpg(os.getpgid(stray.pid), signal.SIGKILL)
            stray.wait(timeout=LOAD_SLACK_SECONDS)


def test_a_non_ascii_call_under_the_socket_ceiling_reaches_the_upstream(
    tmp_path: Path,
) -> None:
    """Measure the line the upstream receives for a request the socket accepts.

    The broker forwards a rebuilt request re-encoded with ensure_ascii, so a
    request of 2-byte characters arrives at about three times its size. This
    client request is under the broker's ceiling; the forwarded line is past
    that number of characters, which is what the scripted upstream's ceiling
    has to allow.
    """
    from mcp_broker.schema import DEFAULT_SOCKET_MAX_REQUEST_BYTES

    padding = "é" * (CLIENT_REQUEST_BYTES // 2)
    request = {
        "jsonrpc": "2.0",
        "id": "wide",
        "method": "tools/call",
        "params": {
            "name": "scripted.echo",
            "arguments": {"message": "ok", "padding": padding},
        },
    }
    payload = (
        json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        + b"\n"
    )
    forwarded = json.dumps(
        {
            "id": "wide",
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {
                "arguments": {"message": "ok", "padding": padding},
                "name": "echo",
            },
        },
        sort_keys=True,
    )

    assert len(payload) <= DEFAULT_SOCKET_MAX_REQUEST_BYTES
    assert len(forwarded) > DEFAULT_SOCKET_MAX_REQUEST_BYTES

    with DaemonProcess(tmp_path, call_timeout_seconds=30) as harness:
        _initialize(harness)
        answer = _raw_socket_call(harness.socket_path, payload)

        assert answer["result"]["content"] == [{"type": "text", "text": "ok"}]
        records = [
            json.loads(line)
            for line in harness.requests_log.read_text(encoding="utf-8").splitlines()
        ]
        call = next(record for record in records if record["method"] == "tools/call")
        assert call["params"]["arguments"]["padding"] == padding, (
            "the upstream received the whole non-ASCII body"
        )


def _raw_socket_call(socket_path: Path, payload: bytes) -> dict[str, Any]:
    """One request written verbatim, for bytes the shim would re-encode."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(LOAD_SLACK_SECONDS)
        client.connect(str(socket_path))
        client.sendall(payload)
        chunks: list[bytes] = []
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if chunk.endswith(b"\n"):
                break
    return json.loads(b"".join(chunks))


def test_start_refuses_while_the_daemon_runs(daemon: DaemonProcess) -> None:
    assert daemon.process is not None
    pid = daemon.process.pid

    with pytest.raises(HarnessError, match=r"^the daemon is already running$"):
        daemon.start()

    assert daemon.process.pid == pid
    assert daemon.running


def test_start_reports_a_daemon_that_exits_before_it_answers(tmp_path: Path) -> None:
    with DaemonProcess(tmp_path) as first:
        assert first.process is not None
        # Same directory, so the same runtime root and the same daemon lock.
        second = DaemonProcess(tmp_path)
        try:
            with pytest.raises(HarnessError) as raised:
                second.start()
        finally:
            second.close()
        assert first.running

    message = str(raised.value)
    assert message.startswith("the daemon exited with 1 before it answered:\n")
    assert f"broker daemon already running: pid {first.process.pid}" in message
    # The traceback names this tree's daemon module: the process ran the code
    # the test imported, not an installed copy.
    assert str(Path(mcp_broker.__file__).resolve().parent / "daemon.py") in message


def test_a_start_that_fails_inside_with_still_cleans_up(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path, ready_seconds=0)
    with pytest.raises(HarnessError, match=r"^the daemon did not answer within 0 seconds:"):
        with harness:
            pytest.fail("the body ran although start() raised")

    assert harness.process is not None
    assert harness.process.returncode == -signal.SIGKILL
    assert not harness.socket_dir.exists()


def test_start_gives_up_after_its_wait_and_kills_the_daemon(tmp_path: Path) -> None:
    harness = DaemonProcess(tmp_path, ready_seconds=0)
    try:
        with pytest.raises(HarnessError) as raised:
            harness.start()
        assert harness.process is not None
        assert harness.process.returncode == -signal.SIGKILL
        assert not harness.running
    finally:
        harness.close()

    assert str(raised.value) == (
        "the daemon did not answer within 0 seconds:\n" + harness.log_path.read_text()
    )
    assert not harness.socket_dir.exists()


def test_the_harness_lays_out_a_short_socket_and_a_loadable_config(
    tmp_path: Path,
) -> None:
    harness = DaemonProcess(tmp_path, call_timeout_seconds=4)
    try:
        config = BrokerConfig.from_file(harness.config_path)
        assert harness.config_path == tmp_path / "broker.yaml"
        assert harness.runtime_root == tmp_path / "runtime"
        assert harness.log_path == tmp_path / "daemon.log"
        assert harness.socket_dir.parent == Path("/tmp")
        assert harness.socket_dir.name.startswith("mb-")
        assert harness.socket_path == harness.socket_dir / "broker.sock"
        assert len(str(harness.socket_path)) < 104
        assert config.runtime.socket_path == harness.socket_path
        assert config.runtime.root == harness.runtime_root
        assert config.upstreams["scripted"].health.call_timeout_seconds == 4
        assert harness.requests_log == (
            harness.runtime_root / "state" / "upstreams" / "scripted" / "requests.jsonl"
        )
        assert harness.client.socket_path == harness.socket_path
        assert harness.client.profile == "harness"
        assert harness.process is None
        assert not harness.running
    finally:
        harness.close()

    assert not harness.socket_dir.exists()
