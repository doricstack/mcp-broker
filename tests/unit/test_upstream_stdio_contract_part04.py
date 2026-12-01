import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, cast
import pytest
from tests.support.repo_root import repo_root_for
from tests.support.upstream_processes import exited_leader, running_leader
from mcp_broker.config import UpstreamConfig
from mcp_broker.process_table import wait_for_exit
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
from mcp_broker.watchdog import sample_process_group
pytestmark = pytest.mark.unit
STDIO_HAPPY_PATH_TIMEOUT_SECONDS = 3
STDIO_ERROR_PATH_TIMEOUT_SECONDS = 3
STDIO_CONTRACT_ROOT = repo_root_for(Path(__file__))


def test_stdio_error_path_calls_use_a_budget_that_survives_parallel_load() -> None:
    """A bare one-second budget is either a speed test or a bug.

    Under xdist these calls expired before the worker answered, so the test failed
    on a timeout instead of the invalid response it asserts, which aborted a
    release gate. Two intents need two names: a test expecting a non-timeout error
    uses STDIO_ERROR_PATH_TIMEOUT_SECONDS, and a test that provokes the timeout
    itself uses STDIO_FORCED_TIMEOUT_SECONDS. Neither is a bare literal.
    """
    offenders: list[str] = []
    for path in sorted(STDIO_CONTRACT_ROOT.glob(
            "tests/unit/test_upstream_stdio_contract_part0*.py")):
        for number, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1):
            # Matches a real call site, not this test's own pattern literal.
            if re.search(r"timeout_seconds=1\s*[,)]", line):
                offenders.append(f"{path.name}:{number}")
    assert offenders == [], f"unnamed one-second subprocess budgets: {offenders}"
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
class StubbornProcess:
    pid = 999999999
    stdin = io.BytesIO()
    stdout = io.BytesIO()
    stderr = io.BytesIO()

    def __init__(self) -> None:
        self.waits = 0
        self.returncode: int | None = None
        self.wait_timeouts: list[float] = []

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, *, timeout: float) -> int:
        self.waits += 1
        self.wait_timeouts.append(timeout)
        if self.waits == 1:
            raise subprocess.TimeoutExpired("fake", timeout)
        self.returncode = 0
        return self.returncode
class NeverExitsProcess:
    pid = 999999997
    stdin = io.BytesIO()
    stdout = io.BytesIO()
    stderr = io.BytesIO()

    def __init__(self) -> None:
        self.waits = 0
        self.wait_timeouts: list[float] = []

    def poll(self) -> None:
        return None

    def wait(self, *, timeout: float) -> int:
        self.waits += 1
        self.wait_timeouts.append(timeout)
        raise subprocess.TimeoutExpired("fake", timeout)

    def kill(self) -> None:
        return None
class RecordingDrainer:
    def __init__(self) -> None:
        self.join_timeouts: list[float] = []

    def join(self, *, timeout: float) -> None:
        self.join_timeouts.append(timeout)

    def is_alive(self) -> bool:
        return False
def _script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body.strip() + "\n", encoding="utf-8")
    return path

# Writes what it was started with, then stays up until the broker stops it.
START_REPORTING_WORKER = """
import json, os, stat, sys, time

names = ("STATIC_ENV", "PROJECT_DIR", "MCP_BROKER_CLIENT_CWD", "MCP_BROKER_UPSTREAM_STATE_DIR")
report = {
    "args": sys.argv[2:],
    "cwd": os.getcwd(),
    "pipes": [stat.S_ISFIFO(os.fstat(number).st_mode) for number in (0, 1, 2)],
    "leads_session": os.getsid(0) == os.getpid(),
    "env": {name: os.environ[name] for name in names if name in os.environ},
}
with open(sys.argv[1] + ".next", "w") as handle:
    json.dump(report, handle)
os.replace(sys.argv[1] + ".next", sys.argv[1])
time.sleep(30)
"""

def _start_report(path: Path) -> dict[str, object]:
    deadline = time.monotonic() + 5
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))

def test_stdio_upstream_rejects_bad_tools_list_response(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "bad_tools_worker.py",
        """
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "initialize":
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {
                "protocolVersion": request["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "0.0.1"},
            },
        }), flush=True)
        continue
    if request["method"] == "notifications/initialized":
        continue
    print(json.dumps({
        "jsonrpc": "2.0",
        "id": request["id"],
        "result": {"tools": "bad"}
    }), flush=True)
""",
    )
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable, args=[str(script)]),
        runtime_state_dir=tmp_path / "state",
    )

    try:
        with pytest.raises(
            StdioUpstreamError,
            match="upstream tools/list response invalid: fake",
        ):
            client.list_tools(timeout_seconds=STDIO_ERROR_PATH_TIMEOUT_SECONDS)
        assert (
            client.health_snapshot()["last_error"]
            == "upstream tools/list response invalid: fake"
        )
    finally:
        client.stop()

def test_stdio_upstream_rejects_non_object_tools_list_entries(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "bad_tools_entry_worker.py",
        """
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "initialize":
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {
                "protocolVersion": request["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "0.0.1"},
            },
        }), flush=True)
        continue
    if request["method"] == "notifications/initialized":
        continue
    print(json.dumps({
        "jsonrpc": "2.0",
        "id": request["id"],
        "result": {"tools": [{"name": "good"}, "bad"]}
    }), flush=True)
""",
    )
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable, args=[str(script)]),
        runtime_state_dir=tmp_path / "state",
    )

    try:
        with pytest.raises(
            StdioUpstreamError,
            match="upstream tools/list response invalid: fake",
        ):
            client.list_tools(timeout_seconds=STDIO_ERROR_PATH_TIMEOUT_SECONDS)
    finally:
        client.stop()

def test_stdio_upstream_reports_health_snapshot(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "health_worker.py",
        """
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {}}), flush=True)
""",
    )
    upstream = UpstreamConfig(name="fake", command=sys.executable, args=[str(script)])
    client = StdioUpstreamProcess(upstream, runtime_state_dir=tmp_path / "state")

    assert client.health_snapshot() == {
        "state": "configured",
        "pid": None,
        "cpu_percent": None,
        "memory_mb": None,
        "restarts": 0,
        "last_error": None,
    }
    try:
        client.call_tool("fake.echo", {}, timeout_seconds=STDIO_HAPPY_PATH_TIMEOUT_SECONDS)
        snapshot = client.health_snapshot()

        assert client.status == "running"
        assert snapshot["state"] == "running"
        assert isinstance(snapshot["pid"], int)
        assert isinstance(snapshot["cpu_percent"], float)
        assert snapshot["memory_mb"] is None or isinstance(snapshot["memory_mb"], float)
        assert snapshot["restarts"] == 0
        assert snapshot["last_error"] is None
    finally:
        client.stop()

def test_stdio_upstream_health_samples_the_running_process_group(tmp_path: Path) -> None:
    resident_mb = 96
    member = (
        "import time; held = bytearray(b'1') * (" + str(resident_mb) + " * 1024 * 1024); "
        "print('ready', flush=True); time.sleep(30)"
    )
    leader = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {member!r}]); time.sleep(30)"
    )
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    process = subprocess.Popen(
        [sys.executable, "-c", leader],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    client._process = cast(Any, process)

    try:
        assert process.stdout is not None
        assert process.stdout.readline() == b"ready\n"
        snapshot = client.health_snapshot()
        assert snapshot["state"] == "running"
        assert snapshot["pid"] == process.pid
        assert isinstance(snapshot["cpu_percent"], float)
        # The leader alone is far smaller than what its group member holds.
        assert cast(float, snapshot["memory_mb"]) >= resident_mb
    finally:
        client.stop(timeout_seconds=1.0)

def test_stdio_upstream_reports_exited_status_and_restarts(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "one_shot_worker.py",
        """
import json
import sys

request = json.loads(sys.stdin.readline())
print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {}}), flush=True)
""",
    )
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable, args=[str(script)]),
        runtime_state_dir=tmp_path / "state",
    )

    try:
        client.call_tool("fake.echo", {}, timeout_seconds=STDIO_HAPPY_PATH_TIMEOUT_SECONDS)
        process = cast(subprocess.Popen[bytes], client._process)
        process.wait(timeout=1)

        assert client.status == "exited"

        client.call_tool("fake.echo", {}, timeout_seconds=STDIO_HAPPY_PATH_TIMEOUT_SECONDS)

        assert client.health_snapshot()["restarts"] == 1
    finally:
        client.stop()

def test_stdio_upstream_ensure_running_restarts_exited_process(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "long_running_worker.py",
        """
import time

time.sleep(30)
""",
    )
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable, args=[str(script)]),
        runtime_state_dir=tmp_path / "state",
    )

    try:
        client.ensure_running()
        first_process = cast(subprocess.Popen[bytes], client._process)
        first_process.terminate()
        first_process.wait(timeout=2)

        client.ensure_running()

        assert client.health_snapshot()["state"] == "running"
        assert client.health_snapshot()["restarts"] == 1
    finally:
        client.stop()

def test_stdio_upstream_start_uses_subprocess_contract_and_session_environment(
    tmp_path: Path,
) -> None:
    worker = _script(tmp_path, "report_start.py", START_REPORTING_WORKER)
    report_path = tmp_path / "start-report.json"
    work = tmp_path / "work"
    work.mkdir()
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="fake",
            command=sys.executable,
            args=[str(worker), str(report_path), "--serve"],
            working_dir=work,
            env={"STATIC_ENV": "HOME"},
            session_env={"PROJECT_DIR": "client_cwd"},
        ),
        runtime_state_dir=tmp_path / "state",
        session_context={"client_cwd": str(tmp_path / "project")},
    )
    client._initialized = True
    client._stdout_buffer = b'{"stale": true}\n'

    try:
        client.ensure_running()
        report = _start_report(report_path)
    finally:
        client.stop(timeout_seconds=1.0)

    assert report["args"] == ["--serve"]
    assert Path(cast(str, report["cwd"])).resolve() == work.resolve()
    assert report["pipes"] == [True, True, True]
    assert report["leads_session"] is True
    assert report["env"] == {
        "STATIC_ENV": os.environ["HOME"],
        "PROJECT_DIR": str(tmp_path / "project"),
        "MCP_BROKER_CLIENT_CWD": str(tmp_path / "project"),
        "MCP_BROKER_UPSTREAM_STATE_DIR": str(tmp_path / "state" / "upstreams" / "fake"),
    }
    assert (tmp_path / "state" / "upstreams" / "fake").is_dir()
    assert client._initialized is False
    assert client._stdout_buffer == b""

def test_stdio_upstream_start_defaults_missing_client_cwd_to_empty_string(
    tmp_path: Path,
) -> None:
    worker = _script(tmp_path, "report_start.py", START_REPORTING_WORKER)
    report_path = tmp_path / "start-report.json"
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="fake",
            command=sys.executable,
            args=[str(worker), str(report_path)],
        ),
        runtime_state_dir=tmp_path / "state",
    )

    try:
        client.ensure_running()
        report = _start_report(report_path)
    finally:
        client.stop(timeout_seconds=1.0)

    assert cast(dict[str, str], report["env"])["MCP_BROKER_CLIENT_CWD"] == ""

def test_stdio_upstream_start_fails_when_stderr_pipe_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    class StartedProcess:
        pid = 999999998
        stdin = io.BytesIO()
        stdout = io.BytesIO()
        stderr = None

        def poll(self) -> None:
            return None

    def fake_popen(args: list[str], **kwargs: object) -> StartedProcess:
        return StartedProcess()

    monkeypatch.setattr(upstream_stdio.subprocess, "Popen", fake_popen)
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command="/bin/fake"),
        runtime_state_dir=tmp_path / "state",
    )

    with pytest.raises(StdioUpstreamError, match="upstream stderr closed: fake"):
        client.ensure_running()

    assert client._stderr_drainer is None

def test_stdio_upstream_restart_emits_restart_event(tmp_path: Path) -> None:
    events: list[dict[str, object]] = []
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=str(tmp_path / "absent")),
        runtime_state_dir=tmp_path / "state",
        event_logger=lambda event, upstream, fields: events.append(
            {"event": event, "upstream": upstream} | fields
        ),
    )

    with exited_leader() as process:
        client._process = process
        with pytest.raises(StdioUpstreamError, match="upstream failed to start: fake: .*absent"):
            client._start()

    assert {
        "event": "upstream.restart",
        "upstream": "fake",
        "restart_count": 1,
    } in events
    assert {
        "event": "upstream.backoff",
        "upstream": "fake",
        "state": "backoff",
    } in events

def test_stdio_upstream_restart_preserves_incremental_restart_count_after_failure(
    tmp_path: Path,
) -> None:
    events: list[dict[str, object]] = []
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=str(tmp_path / "absent")),
        runtime_state_dir=tmp_path / "state",
        event_logger=lambda event, upstream, fields: events.append(
            {"event": event, "upstream": upstream} | fields
        ),
    )
    drainer = RecordingDrainer()
    client._stderr_drainer = drainer
    client._restart_count = 4

    with exited_leader() as process:
        client._process = process
        with pytest.raises(StdioUpstreamError, match="upstream failed to start: fake: .*absent"):
            client._start()
        assert process.returncode == 0

    assert drainer.join_timeouts == [KILL_WAIT_SECONDS]
    assert client._stderr_drainer is None
    assert client.health_snapshot()["restarts"] == 5
    assert {
        "event": "upstream.restart",
        "upstream": "fake",
        "restart_count": 5,
    } in events

def test_stdio_upstream_ensure_running_maps_unexpected_restart_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    monkeypatch.setattr(
        upstream_stdio.subprocess,
        "Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("spawn bug")),
    )

    with pytest.raises(StdioUpstreamError, match="upstream failed to restart: fake: spawn bug"):
        client.ensure_running()

    assert client.health_snapshot()["last_error"] == "spawn bug"

def test_stdio_upstream_ensure_running_clears_prior_error_on_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    client._last_error = "old failure"
    monkeypatch.setattr(upstream_stdio.StdioUpstreamProcess, "_start", lambda self: None)

    client.ensure_running()

    assert client.health_snapshot()["last_error"] is None

def test_stdio_upstream_ensure_running_records_start_failure(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=str(tmp_path / "missing-command")),
        runtime_state_dir=tmp_path / "state",
    )

    with pytest.raises(StdioUpstreamError, match="upstream failed to start: fake"):
        client.ensure_running()

    assert "upstream failed to start: fake" in str(client.health_snapshot()["last_error"])

def test_stdio_upstream_maps_start_failure(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=str(tmp_path / "missing-command")),
        runtime_state_dir=tmp_path / "state",
    )

    with pytest.raises(StdioUpstreamError, match="upstream failed to start: fake"):
        client.call_tool("fake.echo", {}, timeout_seconds=STDIO_ERROR_PATH_TIMEOUT_SECONDS)

    assert "upstream failed to start: fake" in str(client.health_snapshot()["last_error"])

@pytest.mark.error_simulation
def test_stdio_upstream_health_handles_a_leader_that_exits_while_sampled(
    tmp_path: Path,
) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    with running_leader() as process:
        client._process = process

        def leader_exits_during_the_sample(group: int) -> tuple[float, float | None]:
            sample = sample_process_group(group)
            process.kill()
            assert wait_for_exit(process, 5)
            return sample

        try:
            assert client.health_snapshot(sampler=leader_exits_during_the_sample) == {
                "state": "exited",
                "pid": None,
                "cpu_percent": None,
                "memory_mb": None,
                "restarts": 0,
                "last_error": None,
            }
        finally:
            client.stop()
