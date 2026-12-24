import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any, cast
import pytest
from tests.support.refused_resources import no_new_threads, processes_started
from tests.support.upstream_processes import (
    child_that_leads_no_group,
    exited_leader,
    leader_whose_group_outlives_sigkill,
    running_leader,
)
from mcp_broker.config import UpstreamConfig
from mcp_broker.process_table import (
    group_members,
    signal_child_group,
    signal_group,
    wait_for_empty_group,
)
from mcp_broker.upstream_process import (
    KILL_WAIT_SECONDS,
    PROCESS_GROUP_VERIFY_SECONDS,
    STOP_TIMEOUT_SECONDS,
)
from mcp_broker.stdio_pipes import (
    read_stderr_chunk,
    start_stderr_drainer,
)
from mcp_broker.stdio_responses import (
    format_response_error,
    is_jsonrpc_notification,
)
from mcp_broker.upstream_stdio import (
    StdioUpstreamError,
    StdioUpstreamProcess,
    StdioUpstreamTimeout,
    _wait_for_process_group_stop,
)
pytestmark = pytest.mark.unit
STDIO_HAPPY_PATH_TIMEOUT_SECONDS = 3
class ClosedPipeProcess:
    def __init__(self, *, stdin: object | None, stdout: object | None) -> None:
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = None
class BrokenPipeStdin:
    def write(self, _payload: bytes) -> int:
        raise BrokenPipeError

    def flush(self) -> None:
        raise AssertionError("flush should not run after a broken pipe")
class RecordingStdin:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.flushes = 0

    def write(self, payload: bytes) -> int:
        self.writes.append(payload)
        return len(payload)

    def flush(self) -> None:
        self.flushes += 1
class FilenoOnly:
    def fileno(self) -> int:
        return 0
class ExitedProcessWithPipes:
    def __init__(self, *, stdin: object | None = io.BytesIO()) -> None:
        self.pid = 999999999
        self.stdin = stdin
        self.stdout = io.BytesIO()
        self.stderr = io.BytesIO()

    def poll(self) -> int:
        return 0
class RunningProcessForHealth:
    pid = 999999998
    stdin = io.BytesIO()
    stdout = io.BytesIO()
    stderr = io.BytesIO()

    def poll(self) -> None:
        return None
class RecordingDrainer:
    def __init__(self) -> None:
        self.join_timeouts: list[float] = []

    def join(self, *, timeout: float) -> None:
        self.join_timeouts.append(timeout)

    def is_alive(self) -> bool:
        return False


def _closed_pipes(process: subprocess.Popen[bytes]) -> list[bool]:
    streams = (process.stdin, process.stdout, process.stderr)
    return [stream is not None and stream.closed for stream in streams]


def _late_drainer(
    process: subprocess.Popen[bytes], stderr_closed: list[bool]
) -> threading.Thread:
    """Still reading after stdout closes, then notes whether stderr is still open."""

    def drain() -> None:
        deadline = time.monotonic() + 10
        while not _closed_pipes(process)[1] and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(KILL_WAIT_SECONDS / 5)
        stderr_closed.append(_closed_pipes(process)[2])
        # A drainer owns the pipe it reads, and closes it when it is done.
        assert process.stderr is not None
        process.stderr.close()

    return threading.Thread(target=drain, daemon=True)


def test_stdio_upstream_initial_state_is_explicit(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )

    assert isinstance(client._last_activity_monotonic, float)
    assert client._last_error is None
    assert client._initialized is False
    assert client._client_capabilities == {}
    assert client.session_context == {}
    assert client._process_metadata_name == client.upstream.name
    assert client._process is None
    assert client._process_marker is None
    assert client._runtime_paths is None
    assert client._event_logger is None
    assert client._next_id == 0
    assert client._restart_count == 0
    assert client._stdout_buffer == b""


def test_stdio_initial_capabilities_are_independent_per_client(tmp_path: Path) -> None:
    upstream = UpstreamConfig(name="fake", command=sys.executable)
    first = StdioUpstreamProcess(upstream, runtime_state_dir=tmp_path / "first")
    second = StdioUpstreamProcess(upstream, runtime_state_dir=tmp_path / "second")

    assert first._client_capabilities == second._client_capabilities == {}
    first._client_capabilities["elicitation"] = {}
    assert first._client_capabilities == {"elicitation": {}}
    assert second._client_capabilities == {}


def test_read_response_preserves_elicitation_disconnect_reason(tmp_path: Path) -> None:
    from mcp_broker.elicitation import ElicitationRelayError, elicitation_scope

    class DisconnectedHost:
        def __init__(self) -> None:
            self.timeout = None
            self.sent: list[bytes] = []

        def gettimeout(self):
            return self.timeout

        def settimeout(self, value):
            self.timeout = value

        def sendall(self, payload: bytes) -> None:
            self.sent.append(payload)

        def recv(self, _size: int) -> bytes:
            return b""

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable, relay_elicitation=True),
        runtime_state_dir=tmp_path,
    )
    request = {"jsonrpc": "2.0", "id": "approval", "method": "elicitation/create", "params": {}}
    client._stdout_buffer = json.dumps(request).encode("utf-8") + b"\n"
    stdin = io.BytesIO()
    process = ClosedPipeProcess(stdin=stdin, stdout=io.BytesIO())
    host = DisconnectedHost()
    host_request = {"params": {"broker_client_capabilities": {"elicitation": {}}}}

    with elicitation_scope(host, host_request, 4096):
        with pytest.raises(StdioUpstreamTimeout) as caught:
            client._read_response(process, timeout_seconds=3, expected_id=7)

    assert str(caught.value) == "Elicitation host disconnected"
    assert isinstance(caught.value.__cause__, ElicitationRelayError)
    assert str(caught.value.__cause__) == str(caught.value)
    assert stdin.getvalue() == b""
    assert len(host.sent) == 1
    outbound = json.loads(host.sent[0])
    assert outbound["id"] != request["id"]
    assert {key: value for key, value in outbound.items() if key != "id"} == {
        key: value for key, value in request.items() if key != "id"
    }
    assert host.timeout is None


def test_stdio_upstream_metadata_writer_requires_process_and_runtime_paths(
    tmp_path: Path,
) -> None:
    without_paths = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    without_paths._process = cast(Any, RunningProcessForHealth())
    without_paths._write_process_metadata()

    from mcp_broker.runtime_reaper import RuntimePaths

    without_process = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=RuntimePaths.from_root(tmp_path / "runtime"),
    )
    without_process._write_process_metadata()

    assert without_paths._process_metadata_path is None
    assert without_process._process_metadata_path is None


@pytest.mark.error_simulation
def test_stdio_upstream_stop_records_first_sigkill_timeout(tmp_path: Path) -> None:
    with child_that_leads_no_group() as process:

        def end_at_final_cleanup(event: str, _upstream: str, fields: dict[str, object]) -> None:
            if event == "upstream.kill" and fields["reason"] == "final_cleanup":
                process.kill()

        client = StdioUpstreamProcess(
            UpstreamConfig(name="fake", command=sys.executable),
            runtime_state_dir=tmp_path / "state",
            event_logger=end_at_final_cleanup,
        )
        client._process = process

        client.stop(timeout_seconds=0.0)

        assert client._last_error == "upstream did not exit after SIGKILL: fake"


@pytest.mark.error_simulation
def test_stdio_upstream_stop_records_final_sigkill_timeout_before_direct_kill(
    tmp_path: Path,
) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    with child_that_leads_no_group() as process:
        client._process = process

        client.stop(timeout_seconds=0.0)

        assert process.returncode == -signal.SIGKILL
        assert client._last_error == "upstream did not exit after final SIGKILL: fake"
def _script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body.strip() + "\n", encoding="utf-8")
    return path

@pytest.mark.error_simulation
def test_stdio_upstream_stop_leaves_a_record_under_its_name_that_it_did_not_write(
    tmp_path: Path,
) -> None:
    from mcp_broker.runtime_reaper import RuntimePaths, write_process_metadata

    paths = RuntimePaths.from_root(tmp_path / "runtime")
    metadata_path = write_process_metadata(
        paths,
        name="fake",
        pid=400_999_999,
        process_group_id=400_999_999,
        broker_pid=os.getpid(),
    )
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=paths,
    )
    with exited_leader() as process:
        client._process = process

        client.stop()

    # The reaper judges it by the process it names; this client cannot.
    assert json.loads(metadata_path.read_text(encoding="utf-8"))["pid"] == 400_999_999
    assert client._process is None

def test_stdio_upstream_writes_and_removes_cached_process_metadata(
    tmp_path: Path,
) -> None:
    from mcp_broker import runtime_reaper
    from mcp_broker.runtime_reaper import RuntimePaths

    paths = RuntimePaths.from_root(tmp_path / "runtime")
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=paths,
    )
    metadata_path = paths.upstream_pid_dir / "fake.json"

    with running_leader() as process:
        client._process = process
        client._process_marker = "recorded-mark"
        client._write_process_metadata()
        started = runtime_reaper.process_start_time(process.pid)
        broker_started = runtime_reaper.process_start_time(os.getpid())

        assert started is not None and broker_started is not None
        assert client._process_metadata_path == metadata_path
        assert json.loads(metadata_path.read_text(encoding="utf-8")) == {
            "boot_id": runtime_reaper.boot_identity(),
            "broker_pid": os.getpid(),
            "broker_start_time": broker_started,
            "marker": "recorded-mark",
            "name": "fake",
            "owner": "mcp-broker",
            "pid": process.pid,
            # The spawn starts a session, so the leader's number names the group.
            "process_group_id": process.pid,
            "start_time": started,
        }

        client._remove_process_metadata()

        assert not metadata_path.exists()
        assert client._process_metadata_path is None
        client.stop()

def test_stdio_upstream_remove_metadata_prefers_cached_path_over_runtime_name(
    tmp_path: Path,
) -> None:
    from mcp_broker.runtime_reaper import RuntimePaths

    paths = RuntimePaths.from_root(tmp_path / "runtime")
    paths.ensure()
    cached_path = tmp_path / "custom-metadata.json"
    fallback_path = paths.upstream_pid_dir / "fake.json"
    cached_path.write_text("cached", encoding="utf-8")
    fallback_path.write_text("fallback", encoding="utf-8")
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=paths,
    )
    client._process_metadata_path = cached_path

    client._remove_process_metadata()

    assert not cached_path.exists()
    assert fallback_path.read_text(encoding="utf-8") == "fallback"
    assert client._process_metadata_path is None

def test_stdio_upstream_remove_metadata_leaves_a_record_it_did_not_write(
    tmp_path: Path,
) -> None:
    from mcp_broker.runtime_reaper import RuntimePaths

    paths = RuntimePaths.from_root(tmp_path / "runtime")
    paths.ensure()
    record = paths.upstream_pid_dir / "fake.json"
    record.write_text('{"pid": 1}', encoding="utf-8")
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=paths,
    )

    client._remove_process_metadata()

    assert record.read_text(encoding="utf-8") == '{"pid": 1}'
    assert client._process_metadata_path is None

def test_stdio_upstream_remove_metadata_tolerates_missing_cached_path(
    tmp_path: Path,
) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    client._process_metadata_path = tmp_path / "already-gone.json"

    client._remove_process_metadata()

    assert client._process_metadata_path is None

@pytest.mark.error_simulation
def test_stdio_upstream_stop_handles_parent_that_survives_sigkill(tmp_path: Path) -> None:
    asked: list[int] = []
    # No process survives SIGKILL, so the direct kill is handed in and sends none.
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        direct_kill=lambda process: asked.append(process.pid),
    )
    with child_that_leads_no_group() as process:
        client._process = process

        stop_seconds = 4 * KILL_WAIT_SECONDS
        started = time.monotonic()
        assert client.stop(timeout_seconds=stop_seconds) == ()

        # The stop timeout after SIGTERM and again after SIGKILL, then the kill
        # wait after the final signal and after the direct kill.
        assert time.monotonic() - started >= 2 * stop_seconds + 2 * KILL_WAIT_SECONDS
        assert asked == [process.pid]
        assert process.returncode is None
        assert client.health_snapshot()["last_error"] == (
            "upstream did not exit after direct SIGKILL: fake"
        )
        assert client._process is None

@pytest.mark.error_simulation
def test_stdio_process_group_wait_reports_the_members_still_there_at_the_deadline() -> None:
    with running_leader() as leader:
        started = time.monotonic()

        assert _wait_for_process_group_stop(leader.pid) == (leader.pid,)

        assert time.monotonic() - started >= PROCESS_GROUP_VERIFY_SECONDS
        assert leader.poll() is None

def test_a_group_wait_with_no_time_left_still_looks_once() -> None:
    with running_leader() as leader:
        assert wait_for_empty_group(leader.pid, 0) == (leader.pid,)

    assert wait_for_empty_group(leader.pid, 0) == ()

def test_a_group_wait_returns_as_soon_as_the_group_empties() -> None:
    with running_leader() as leader:

        def end_the_leader() -> None:
            leader.kill()
            leader.wait(timeout=5)

        ending = threading.Timer(0.2, end_the_leader)
        started = time.monotonic()
        ending.start()
        try:
            remaining = wait_for_empty_group(leader.pid, 20)
        finally:
            ending.join(timeout=5)

        assert remaining == ()
        assert 0.2 <= time.monotonic() - started < 10

def test_stdio_process_group_members_finds_a_group_that_is_not_a_session() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        preexec_fn=os.setpgrp,
    )
    try:
        assert os.getsid(process.pid) != process.pid
        assert group_members(process.pid) == (process.pid,)
    finally:
        process.kill()
        process.wait(timeout=5)

    assert group_members(process.pid) == ()

@pytest.mark.error_simulation
def test_stdio_process_group_helpers_ignore_vanished_or_forbidden_processes() -> None:
    with child_that_leads_no_group() as follower:
        # No group carries this number: the kernel answers that none exists.
        signal_group(follower.pid, signal.SIGTERM)
        assert follower.poll() is None

    # A group holding only an exited leader: macOS refuses it, Linux accepts it.
    with exited_leader() as leader:
        signal_group(leader.pid, signal.SIGTERM)
        assert leader.returncode is None

def test_stdio_process_group_helpers_call_success_paths() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        assert signal_child_group(process, signal.SIGKILL) is True

        assert process.wait(timeout=5) == -signal.SIGKILL
    finally:
        process.kill()
        process.wait(timeout=5)

def test_stdio_process_group_wait_returns_empty_for_missing_group() -> None:
    from mcp_broker import upstream_stdio

    assert upstream_stdio._wait_for_process_group_stop(None) == ()

@pytest.mark.error_simulation
def test_stdio_start_restarts_without_stderr_drainer(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=str(tmp_path / "absent")),
        runtime_state_dir=tmp_path / "state",
    )
    client._stderr_drainer = None

    with exited_leader() as process:
        client._process = process
        with pytest.raises(StdioUpstreamError, match="upstream failed to start: fake: .*absent"):
            client._start()

    assert client.health_snapshot()["restarts"] == 1

def _process_ignoring_sigterm() -> subprocess.Popen[bytes]:
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); time.sleep(30)",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline() == b"ready\n"
    return process


@pytest.mark.error_simulation
def test_stdio_upstream_stop_handles_missing_and_stubborn_process(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    assert client.stop() == ()
    process = _process_ignoring_sigterm()
    client._process = cast(Any, process)

    assert client.stop(timeout_seconds=0.2) == ()

    assert process.returncode == -signal.SIGKILL
    assert client._process is None


@pytest.mark.error_simulation
def test_stdio_upstream_stop_uses_process_group_and_cleanup_contract(
    tmp_path: Path,
) -> None:
    events: list[dict[str, object]] = []
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        event_logger=lambda event, upstream, fields: events.append(
            {"event": event, "upstream": upstream} | fields
        ),
    )
    metadata_path = tmp_path / "fake.json"
    metadata_path.write_text("metadata", encoding="utf-8")
    client._process_metadata_path = metadata_path

    stderr_closed: list[bool] = []

    with leader_whose_group_outlives_sigkill(tmp_path) as (process, member):
        drainer = _late_drainer(process, stderr_closed)
        drainer.start()
        client._process = process
        client._stderr_drainer = drainer

        assert client.stop(timeout_seconds=0.2) == (member,)

        assert process.returncode == -signal.SIGKILL
        # Stop waited for the drainer, and left it stderr to finish reading.
        assert stderr_closed == [False]
        assert _closed_pipes(process) == [True, True, True]

    assert client._stderr_drainer is None
    assert metadata_path.exists()
    assert client._process_metadata_path == metadata_path
    assert events == [
        {
            "event": "upstream.kill",
            "upstream": "fake",
            "signal": "SIGKILL",
            "reason": "stop_timeout",
        },
        {
            "event": "upstream.kill",
            "upstream": "fake",
            "signal": "SIGKILL",
            "reason": "final_cleanup",
        },
        {"event": "upstream.stop", "upstream": "fake", "state": "stopped"},
    ]


@pytest.mark.error_simulation
def test_stdio_upstream_stop_handles_process_group_signal_errors(tmp_path: Path) -> None:
    reasons: list[object] = []
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        event_logger=lambda event, _upstream, fields: reasons.append(fields.get("reason")),
    )
    # All three group signals fail for real: no group carries this child's number.
    with child_that_leads_no_group() as process:
        client._process = process

        assert client.stop(timeout_seconds=0.0) == ()

        assert reasons == ["stop_timeout", "final_cleanup", None]
        assert process.returncode == -signal.SIGKILL
        assert client._process is None


def test_jsonrpc_request_stops_cached_process_when_capabilities_change(tmp_path: Path) -> None:
    script = (
        "import json, os, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if 'id' not in req:\n"
        "        continue\n"
        "    reply = {'jsonrpc': '2.0', 'id': req['id'], 'result': {'pid': os.getpid()}}\n"
        "    sys.stdout.write(json.dumps(reply) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="fake",
            command=sys.executable,
            args=["-c", script],
            relay_elicitation=True,
        ),
        runtime_state_dir=tmp_path / "state",
    )
    try:
        first = client.call_tool("echo", {}, timeout_seconds=5)
        first_pid = first["pid"]
        client._initialized = True
        client._client_capabilities = {"elicitation": {}}

        second = client.call_tool("echo", {}, timeout_seconds=5)

        assert second["pid"] != first_pid
        assert client.pid == second["pid"]
    finally:
        client.stop()


def test_read_response_writes_elicitation_reply_and_reads_final_response(tmp_path: Path) -> None:
    from mcp_broker.elicitation import elicitation_scope

    class ReplyingHost:
        def __init__(self) -> None:
            self.timeout = None
            self.sent: list[bytes] = []
            self._reply: bytes = b""

        def gettimeout(self):
            return self.timeout

        def settimeout(self, value):
            self.timeout = value

        def sendall(self, payload: bytes) -> None:
            self.sent.append(payload)
            outbound = json.loads(payload)
            self._reply = (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": outbound["id"],
                        "result": {"action": "accept", "content": {"ok": True}},
                    }
                ).encode("utf-8")
                + b"\n"
            )

        def recv(self, _size: int) -> bytes:
            reply, self._reply = self._reply, b""
            return reply

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable, relay_elicitation=True),
        runtime_state_dir=tmp_path / "state",
    )
    request = {"jsonrpc": "2.0", "id": "approval", "method": "elicitation/create", "params": {}}
    final = {"jsonrpc": "2.0", "id": 7, "result": {"content": [{"type": "text", "text": "done"}]}}
    client._stdout_buffer = bytearray(
        json.dumps(request).encode("utf-8") + b"\n" + json.dumps(final).encode("utf-8") + b"\n"
    )
    read_end, write_end = os.pipe()
    host = ReplyingHost()
    host_request = {"params": {"broker_client_capabilities": {"elicitation": {}}}}

    with os.fdopen(read_end, "rb") as reader, os.fdopen(write_end, "wb") as stdin:
        process = ClosedPipeProcess(stdin=stdin, stdout=io.BytesIO())
        with elicitation_scope(host, host_request, 4096):
            response = client._read_response(cast(Any, process), timeout_seconds=3, expected_id=7)
        stdin.close()
        written = reader.read()

    assert response == final
    assert json.loads(written) == {
        "jsonrpc": "2.0",
        "id": "approval",
        "result": {"action": "accept", "content": {"ok": True}},
    }


def test_release_process_ignores_a_process_that_is_no_longer_current(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    current = RunningProcessForHealth()
    stale = RunningProcessForHealth()
    client._process = cast(Any, current)

    client._release_process(cast(Any, stale))

    assert client._process is current
    client._process = None


def test_start_rolls_back_and_reraises_when_stderr_drainer_fails(
    tmp_path: Path,
) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="fake",
            command=sys.executable,
            args=["-c", "import time; time.sleep(30)"],
        ),
        runtime_state_dir=tmp_path / "state",
    )

    # The drainer is the one thread a start needs, and the system refuses it.
    with processes_started() as spawned, no_new_threads():
        with pytest.raises(RuntimeError, match="can't start new thread"):
            client._start()

    assert client._process is None
    assert client.pid is None
    # The child ran, and the rollback ended and collected it. The others are ps.
    upstreams = [process for process in spawned if process.args[0] == sys.executable]
    assert [process.returncode for process in upstreams] == [-signal.SIGTERM]


def test_discard_exited_process_is_a_noop_without_a_process(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )

    client._discard_exited_process()

    assert client._process is None


def test_write_process_metadata_sets_aside_existing_unconfirmed_record(tmp_path: Path) -> None:
    from mcp_broker.runtime_reaper import RuntimePaths

    paths = RuntimePaths.from_root(tmp_path / "runtime")
    paths.ensure()
    metadata_path = paths.upstream_pid_dir / "fake.json"
    metadata_path.write_text('{"pid": 1}', encoding="utf-8")
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        runtime_paths=paths,
    )

    with running_leader() as process:
        client._process = process
        client._process_marker = "fresh-mark"
        client._write_process_metadata()
        try:
            orphans = list(paths.upstream_pid_dir.glob("fake.orphan.*.json"))
            assert len(orphans) == 1
            assert orphans[0].read_text(encoding="utf-8") == '{"pid": 1}'
            assert json.loads(metadata_path.read_text(encoding="utf-8"))["pid"] == process.pid
        finally:
            client.stop()
