from collections.abc import Iterator
from contextlib import contextmanager
import errno
import fcntl
import io
import os
from pathlib import Path
import resource
import select
import signal
import subprocess
import sys
import time
from typing import IO, Any, cast
import pytest
from tests.support.upstream_processes import exited_leader_with_open_stdout
from mcp_broker.config import UpstreamConfig
from mcp_broker.runtime_reaper import RuntimePaths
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
    StdioUpstreamExited,
    StdioUpstreamProcess,
    StdioUpstreamTimeout,
    _wait_for_process_group_stop,
)
from mcp_broker.upstream_stdio_lifecycle import StdioUpstreamClosed
pytestmark = pytest.mark.unit
STDIO_HAPPY_PATH_TIMEOUT_SECONDS = 3
STDIO_ERROR_PATH_TIMEOUT_SECONDS = 3
class ClosedPipeProcess:
    def __init__(self, *, stdin: object | None, stdout: object | None) -> None:
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = None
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


@pytest.mark.parametrize(
    ("body", "error_type", "message"),
    [
        (
            """
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps({"jsonrpc": "2.0", "id": "wrong", "result": {}}), flush=True)
""",
            StdioUpstreamError,
            "upstream response id mismatch: fake: expected 0, received id='wrong'",
        ),
        (
            """
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"]}), flush=True)
""",
            StdioUpstreamError,
            "upstream response missing result: fake",
        ),
        (
            """
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    print(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {
                    "code": -32000,
                    "message": "Auth token missing",
                    "data": {"hint": "run login"},
                },
            }
        ),
        flush=True,
    )
""",
            StdioUpstreamError,
            "upstream error from fake: -32000 Auth token missing data={'hint': 'run login'}",
        ),
        (
            """
import sys

for line in sys.stdin:
    print("[]", flush=True)
""",
            StdioUpstreamError,
            "upstream response must be an object: fake",
        ),
        (
            """
import sys

for line in sys.stdin:
    sys.exit(0)
""",
            StdioUpstreamError,
            "upstream exited without response: fake",
        ),
        (
            """
import time

time.sleep(2)
""",
            StdioUpstreamTimeout,
            "upstream timed out: fake",
        ),
    ],
)
def test_stdio_upstream_rejects_bad_responses(
    tmp_path: Path,
    body: str,
    error_type: type[Exception],
    message: str,
) -> None:
    script = _script(tmp_path, "bad_worker.py", body)
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable, args=[str(script)]),
        runtime_state_dir=tmp_path / "state",
    )

    try:
        timeout_seconds = (
            0
            if error_type is StdioUpstreamTimeout
            else STDIO_HAPPY_PATH_TIMEOUT_SECONDS
        )
        with pytest.raises(error_type, match=message):
            client.call_tool("fake.echo", {}, timeout_seconds=timeout_seconds)
        assert client.health_snapshot()["last_error"] == message
    finally:
        client.stop()

def test_stdio_upstream_rejects_closed_pipes(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )

    with pytest.raises(StdioUpstreamExited, match="upstream stdin closed: fake"):
        client._write_request(
            cast(Any, ClosedPipeProcess(stdin=None, stdout=io.BytesIO())),
            {},
            deadline=time.monotonic() + 1,
        )

    with pytest.raises(StdioUpstreamExited, match="upstream stdout closed: fake"):
        client._read_response(
            cast(Any, ClosedPipeProcess(stdin=io.BytesIO(), stdout=None)),
            timeout_seconds=0,
        )

    read_end, write_end = os.pipe()
    os.close(read_end)
    with os.fdopen(write_end, "wb") as broken:
        with pytest.raises(StdioUpstreamExited, match="upstream stdin closed: fake"):
            client._write_request(
                cast(Any, ClosedPipeProcess(stdin=broken, stdout=None)),
                {},
                deadline=time.monotonic() + 1,
            )

    read_end2, write_end2 = os.pipe()
    os.close(read_end2)
    closed_stdin = os.fdopen(write_end2, "wb")
    closed_stdin.close()
    with pytest.raises(StdioUpstreamExited, match="upstream stdin closed: fake"):
        client._write_request(
            cast(Any, ClosedPipeProcess(stdin=closed_stdin, stdout=None)),
            {},
            deadline=time.monotonic() + 1,
        )

def test_stdio_write_request_sorts_keys_and_appends_a_newline(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    read_end, write_end = os.pipe()

    with os.fdopen(read_end, "rb") as reader:
        with os.fdopen(write_end, "wb") as stdin:
            client._write_request(
                cast(Any, ClosedPipeProcess(stdin=stdin, stdout=io.BytesIO())),
                {"z": 2, "a": 1},
                deadline=time.monotonic() + 1,
            )
        assert reader.read() == b'{"a": 1, "z": 2}\n'


def test_stdio_read_response_reports_non_object_payload_directly(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"[]\n")
    os.close(write_fd)

    with os.fdopen(read_fd, "rb") as stdout:
        process = ClosedPipeProcess(stdin=io.BytesIO(), stdout=stdout)
        with pytest.raises(
            StdioUpstreamError,
            match="upstream response must be an object: fake",
        ):
            client._read_response(cast(Any, process), timeout_seconds=STDIO_ERROR_PATH_TIMEOUT_SECONDS)

def test_stdio_jsonrpc_payload_ids_increment_and_omit_absent_params(tmp_path: Path) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )

    first_id, first_payload = client._jsonrpc_payload("tools/list", None)
    second_id, second_payload = client._jsonrpc_payload("tools/call", {})
    third_id, third_payload = client._jsonrpc_payload(
        "tools/call",
        {"name": "fake.echo"},
    )

    assert first_id == 0
    assert first_payload == {"jsonrpc": "2.0", "id": 0, "method": "tools/list"}
    assert second_id == 1
    assert second_payload == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {},
    }
    assert third_id == 2
    assert third_payload == {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "fake.echo"},
    }
    assert client._next_id == 3

def test_stdio_read_stdout_line_returns_buffered_line_without_select(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    client._stdout_buffer = b'{"first": true}\n{"second": true}\n'
    monkeypatch.setattr(
        upstream_stdio.select,
        "select",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("select not needed")),
    )

    assert client._read_stdout_line(io.BytesIO(), deadline=time.monotonic()) == b'{"first": true}'
    assert client._stdout_buffer == b'{"second": true}\n'

def test_stdio_read_stdout_line_reads_from_pipe_and_preserves_extra_bytes(
    tmp_path: Path,
) -> None:
    read_fd, write_fd = os.pipe()
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    os.write(write_fd, b'{"first": true}\n{"second": true}')
    os.close(write_fd)

    with os.fdopen(read_fd, "rb") as stdout:
        assert (
            client._read_stdout_line(stdout, deadline=time.monotonic() + 1)
            == b'{"first": true}'
        )
        assert client._stdout_buffer == b'{"second": true}'

def test_stdio_read_stdout_line_passes_remaining_deadline_to_select(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    class Readable:
        def fileno(self) -> int:
            return 41

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    stdout = Readable()

    def fake_select(
        readers: list[object],
        _writers: list[object],
        _errors: list[object],
        timeout: float,
    ) -> tuple[list[object], list[object], list[object]]:
        assert readers == [stdout]
        assert timeout == pytest.approx(2.5)
        return [stdout], [], []

    def fake_read(fd: int, size: int) -> bytes:
        assert fd == 41
        assert size == 65536
        return b'{"ok": true}\n{"next": true}'

    monkeypatch.setattr(upstream_stdio.time, "monotonic", lambda: 10.0)
    monkeypatch.setattr(upstream_stdio.select, "select", fake_select)
    monkeypatch.setattr(upstream_stdio.os, "read", fake_read)

    assert client._read_stdout_line(cast(Any, stdout), deadline=12.5) == b'{"ok": true}'
    assert client._stdout_buffer == b'{"next": true}'

def test_stdio_read_stdout_line_clamps_expired_deadline_to_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )

    def fake_select(
        _readers: list[object],
        _writers: list[object],
        _errors: list[object],
        timeout: float,
    ) -> tuple[list[object], list[object], list[object]]:
        assert timeout == 0
        return [], [], []

    monkeypatch.setattr(upstream_stdio.time, "monotonic", lambda: 10.0)
    monkeypatch.setattr(upstream_stdio.select, "select", fake_select)

    with pytest.raises(StdioUpstreamTimeout, match="upstream timed out: fake"):
        client._read_stdout_line(FilenoOnly(), deadline=9.0)

def test_stdio_read_stdout_line_appends_chunks_before_splitting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    class Readable:
        def fileno(self) -> int:
            return 41

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    chunks = iter([b'{"ok": ', b'true}\n{"next": true}'])

    monkeypatch.setattr(upstream_stdio.select, "select", lambda *_args, **_kwargs: ([Readable()], [], []))
    monkeypatch.setattr(upstream_stdio.os, "read", lambda _fd, _size: next(chunks))

    result = client._read_stdout_line(cast(Any, Readable()), deadline=time.monotonic() + 1)
    assert type(result) is bytes
    assert result == b'{"ok": true}'
    assert client._stdout_buffer == b'{"next": true}'

def test_stdio_read_stdout_line_times_out_when_pipe_is_not_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    monkeypatch.setattr(upstream_stdio.select, "select", lambda *_args, **_kwargs: ([], [], []))

    with pytest.raises(StdioUpstreamTimeout, match="upstream timed out: fake"):
        client._read_stdout_line(FilenoOnly(), deadline=time.monotonic() + 1)

@pytest.mark.error_simulation
def test_stdio_read_response_reports_exited_process_when_pipe_is_not_readable(
    tmp_path: Path,
) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )

    with exited_leader_with_open_stdout() as process:
        with pytest.raises(StdioUpstreamExited, match="upstream exited without response: fake"):
            # Nothing was written and the pipe is still open: only the exit shows.
            client._read_response(process, timeout_seconds=0)
        assert process.returncode is None

@pytest.mark.error_simulation
def test_stdio_read_stdout_line_reports_eof_before_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    class Readable:
        def fileno(self) -> int:
            return 43

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    reads = 0

    def read_eof(fd: int, size: int) -> bytes:
        nonlocal reads
        assert fd == 43
        assert size == 65536
        reads += 1
        if reads > 1:
            raise AssertionError("EOF must stop after one read")
        return b""

    monkeypatch.setattr(upstream_stdio.select, "select", lambda *_args, **_kwargs: ([Readable()], [], []))
    monkeypatch.setattr(upstream_stdio.os, "read", read_eof)

    with pytest.raises(StdioUpstreamError, match="upstream exited without response: fake"):
        client._read_stdout_line(cast(Any, Readable()), deadline=time.monotonic() + 1)

    assert reads == 1

def test_stdio_read_stdout_line_reports_eof_without_spinning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker import upstream_stdio

    class Readable:
        def fileno(self) -> int:
            return 41

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    reads = 0

    def fake_read(fd: int, size: int) -> bytes:
        nonlocal reads
        assert fd == 41
        assert size == 65536
        reads += 1
        if reads > 1:
            raise AssertionError("EOF must stop after one read")
        return b""

    monkeypatch.setattr(upstream_stdio.select, "select", lambda *_args, **_kwargs: ([Readable()], [], []))
    monkeypatch.setattr(upstream_stdio.os, "read", fake_read)

    with pytest.raises(StdioUpstreamExited, match="upstream exited without response: fake"):
        client._read_stdout_line(cast(Any, Readable()), deadline=time.monotonic() + 1)

    assert reads == 1


@pytest.mark.error_simulation
def test_stdio_read_stdout_line_reports_os_read_error_as_exited(
    tmp_path: Path,
) -> None:
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )

    # A plain file is always ready, and one open only for writing refuses the read.
    with (tmp_path / "write-only").open("wb") as stdout:
        assert select.select([stdout], [], [], 0)[0] == [stdout]
        with pytest.raises(StdioUpstreamExited, match="upstream stdout closed: fake") as caught:
            client._read_stdout_line(stdout, deadline=time.monotonic() + 1)

    assert isinstance(caught.value.__cause__, OSError)
    assert caught.value.__cause__.errno == errno.EBADF


def test_a_call_that_ends_at_end_of_file_leaves_the_client_stopped(tmp_path: Path) -> None:
    """The child is reaped before the caller hears about its exit.

    End of file arrives while the child is still finishing its exit, so
    poll() can report it running for a moment afterwards. A client that
    kept it would answer the next call with the same exit instead of
    starting a fresh child, which is the race a crash and a restart hit
    under load. A child that closes its own stdout and stays alive makes
    that moment deterministic.
    """
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="closer",
            command=sys.executable,
            args=["-c", "import os, time; os.close(1); time.sleep(2)"],
        ),
        runtime_state_dir=tmp_path / "state",
    )
    try:
        with pytest.raises(StdioUpstreamExited, match="upstream exited without response: closer"):
            client.call_tool("anything", {}, timeout_seconds=5)

        assert client.status == "configured"
        assert client.health_snapshot()["pid"] is None
        assert client.health_snapshot()["restarts"] == 1
        with pytest.raises(StdioUpstreamExited, match="upstream exited without response: closer"):
            client.call_tool("anything", {}, timeout_seconds=5)
        assert client.health_snapshot()["restarts"] == 2
    finally:
        client.stop()


def test_a_tools_list_that_ends_at_end_of_file_leaves_the_client_stopped(tmp_path: Path) -> None:
    """The tools/list path resets the same way a call does."""
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="closer",
            command=sys.executable,
            args=["-c", "import os, time; os.close(1); time.sleep(2)"],
        ),
        runtime_state_dir=tmp_path / "state",
    )
    try:
        with pytest.raises(StdioUpstreamExited, match="upstream exited without response: closer"):
            client.list_tools(timeout_seconds=5)

        assert client.status == "configured"
        assert client.health_snapshot()["pid"] is None
        assert client.health_snapshot()["restarts"] == 1
    finally:
        client.stop()


SCRIPTED_ERROR_ANSWER = """
import json
import os
import sys
import time

for line in sys.stdin:
    request = json.loads(line)
    request_id = request.get("id")
    if request["method"] != "tools/call":
        reply = {"jsonrpc": "2.0", "id": request_id, "result": {}}
    elif request["params"]["name"] == "explode":
        reply = {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": "unknown tool: explode"},
        }
    elif request["params"]["name"] == "close_stdout":
        sys.stdout.close()
        time.sleep(2)
        break
    else:
        reply = {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"content": [{"type": "text", "text": str(os.getpid())}]},
        }
    sys.stdout.write(json.dumps(reply) + "\\n")
    sys.stdout.flush()
"""


def test_the_exit_reset_clears_protocol_state_and_counts_the_restart(tmp_path: Path) -> None:
    """The exit reset leaves the same clean state the timeout reset leaves."""
    events: list[dict[str, object]] = []
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
        event_logger=lambda event, upstream, fields: events.append(
            {"event": event, "upstream": upstream} | fields
        ),
    )
    client._initialized = True
    client._stdout_buffer = bytearray(b'{"late": true}\n')
    client._restart_count = 2
    client._last_error = "upstream exited without response: fake"

    client._reset_after_exit_locked()

    assert client._initialized is False
    assert type(client._stdout_buffer) is bytearray
    assert client._stdout_buffer == bytearray()
    assert client.health_snapshot()["restarts"] == 3
    assert client.health_snapshot()["last_error"] == "upstream exited without response: fake"
    assert events == [
        {
            "event": "upstream.restart",
            "upstream": "fake",
            "restart_count": 3,
            "reason": "exited",
        }
    ]


def test_an_upstream_error_answer_keeps_the_same_child_serving(tmp_path: Path) -> None:
    """A JSON-RPC error is the upstream answering, not the child dying.

    The reset that reaps a dead child must not fire here: a healthy upstream
    that reports an unknown tool keeps its session, its pid and its restart
    count. Only a transport failure starts a new child.
    """
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="scripted",
            command=sys.executable,
            args=["-c", SCRIPTED_ERROR_ANSWER],
        ),
        runtime_state_dir=tmp_path / "state",
    )
    try:
        first_text = client.call_tool("echo", {}, timeout_seconds=5)["content"][0]["text"]
        pid = client.health_snapshot()["pid"]
        assert pid is not None
        assert first_text == str(pid)

        with pytest.raises(StdioUpstreamError, match="unknown tool: explode") as caught:
            client.call_tool("explode", {}, timeout_seconds=5)
        assert not isinstance(caught.value, StdioUpstreamExited)

        assert client.status == "running"
        assert client.health_snapshot()["pid"] == pid
        assert client.health_snapshot()["restarts"] == 0
        assert client.call_tool("echo", {}, timeout_seconds=5)["content"][0]["text"] == str(pid)
        assert client.health_snapshot()["pid"] == pid
    finally:
        client.stop()


def test_a_call_after_closed_stdout_starts_a_fresh_child_with_one_restart(tmp_path: Path) -> None:
    """After a closed-stdout crash is reaped, the next call starts a fresh child cleanly."""
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="scripted",
            command=sys.executable,
            args=["-c", SCRIPTED_ERROR_ANSWER],
        ),
        runtime_state_dir=tmp_path / "state",
    )
    try:
        first_pid = client.call_tool("echo", {}, timeout_seconds=5)["content"][0]["text"]
        assert client.health_snapshot()["pid"] == int(first_pid)

        with pytest.raises(StdioUpstreamExited, match="upstream exited without response: scripted"):
            client.call_tool("close_stdout", {}, timeout_seconds=5)

        assert client.status == "configured"
        assert client.health_snapshot()["pid"] is None
        assert client.health_snapshot()["restarts"] == 1

        second_pid = client.call_tool("echo", {}, timeout_seconds=5)["content"][0]["text"]
        assert int(second_pid) != int(first_pid)
        assert client.health_snapshot()["pid"] == int(second_pid)
        assert client.health_snapshot()["restarts"] == 1
    finally:
        client.stop()


def test_closed_client_error_is_distinct_from_exited_and_does_not_count_restarts(
    tmp_path: Path,
) -> None:
    assert issubclass(StdioUpstreamExited, StdioUpstreamError)
    assert issubclass(StdioUpstreamClosed, StdioUpstreamError)
    assert not issubclass(StdioUpstreamClosed, StdioUpstreamExited)
    assert not issubclass(StdioUpstreamExited, StdioUpstreamClosed)

    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=sys.executable),
        runtime_state_dir=tmp_path / "state",
    )
    client.close()

    with pytest.raises(StdioUpstreamClosed) as call_exc:
        client.call_tool("echo", {}, timeout_seconds=5)
    assert not isinstance(call_exc.value, StdioUpstreamExited)

    with pytest.raises(StdioUpstreamClosed) as list_exc:
        client.list_tools(timeout_seconds=5)
    assert not isinstance(list_exc.value, StdioUpstreamExited)

    assert client.health_snapshot()["restarts"] == 0


@contextmanager
def _numbered_past_select(stream: IO[bytes], mode: str) -> Iterator[IO[bytes]]:
    """The same pipe under a descriptor number select() has no room for."""
    fd_setsize = 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    room = 2 * fd_setsize
    if soft == resource.RLIM_INFINITY or soft >= room:
        room = soft
    resource.setrlimit(resource.RLIMIT_NOFILE, (room, hard))
    try:
        number = fcntl.fcntl(stream.fileno(), fcntl.F_DUPFD_CLOEXEC, fd_setsize)
        with os.fdopen(number, mode, buffering=0) as moved:
            yield moved
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_select_fd_out_of_range_does_not_classify_as_exit_or_reap_child(
    tmp_path: Path,
) -> None:
    script = tmp_path / "echo.py"
    script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'protocolVersion': '2025-03-26', 'capabilities': {}, 'serverInfo': {'name': 'echo', 'version': '1'}}}), flush=True)\n"
        "    elif msg.get('method') == 'tools/call':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'content': [{'type': 'text', 'text': 'ok'}]}}), flush=True)\n"
    )
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fd-limit", command=sys.executable, args=(str(script),)),
        runtime_state_dir=tmp_path / "state",
    )
    try:
        assert client.call_tool("echo", {}, timeout_seconds=5)["content"][0]["text"] == "ok"
        live_pid = client.health_snapshot()["pid"]
        assert live_pid is not None

        process = client._process
        assert process is not None and process.stdin is not None and process.stdout is not None
        stdin, stdout = process.stdin, process.stdout

        # A broker holding a thousand descriptors gets its next pipe past FD_SETSIZE.
        try:
            with _numbered_past_select(stdin, "wb") as process.stdin:
                with pytest.raises(
                    StdioUpstreamError, match="upstream stdin select failed: fd-limit"
                ) as stdin_exc:
                    client.call_tool("echo", {}, timeout_seconds=5)
        finally:
            process.stdin = stdin
        assert not isinstance(stdin_exc.value, StdioUpstreamExited)
        assert client.health_snapshot()["pid"] == live_pid
        assert client.health_snapshot()["restarts"] == 0

        # The request goes out on a number select() takes, and the answer cannot be awaited.
        try:
            with _numbered_past_select(stdout, "rb") as process.stdout:
                with pytest.raises(
                    StdioUpstreamError, match="upstream stdout select failed: fd-limit"
                ) as stdout_exc:
                    client.call_tool("echo", {}, timeout_seconds=5)
        finally:
            process.stdout = stdout
        assert not isinstance(stdout_exc.value, StdioUpstreamExited)
        assert client.health_snapshot()["pid"] == live_pid
        assert client.health_snapshot()["restarts"] == 0
    finally:
        client.stop()


def test_reset_after_exit_still_resets_and_preserves_exit_error_if_stop_raises_oserror(
    tmp_path: Path,
) -> None:
    events: list[tuple[str, str, dict[str, object]]] = []
    paths = RuntimePaths.from_root(tmp_path / "runtime")
    client = StdioUpstreamProcess(
        UpstreamConfig(
            name="cleanup-err",
            command=sys.executable,
            # It takes one request, answers half a line and exits.
            args=["-c", "import os, sys; sys.stdin.readline(); os.write(1, b'partial')"],
        ),
        runtime_state_dir=tmp_path / "state",
        event_logger=lambda ev, name, fields: events.append((ev, name, dict(fields))),
        runtime_paths=paths,
    )
    try:
        client.ensure_running()
        client._initialized = True
        # The stop removes the record, and no account can unlink a directory.
        record = paths.upstream_pid_dir / "cleanup-err.json"
        record.unlink()
        record.mkdir()

        with pytest.raises(
            StdioUpstreamExited, match="upstream exited without response: cleanup-err"
        ):
            client.call_tool("echo", {}, timeout_seconds=5)
    finally:
        client.stop()

    # The stop raised: it never got to say it had stopped, and the record is there.
    assert record.is_dir()
    assert "upstream.stop" not in [ev for ev, _, _ in events]
    assert client._initialized is False
    assert client._stdout_buffer == bytearray()
    assert client.health_snapshot()["last_error"] == (
        "upstream exited without response: cleanup-err"
    )
    assert client.health_snapshot()["restarts"] == 1
    assert any(ev == "upstream.restart" and fields.get("reason") == "exited" for ev, _, fields in events)
