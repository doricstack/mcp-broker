from pathlib import Path
from io import BytesIO
import json
import shutil
import sys
import tempfile

import pytest
from tests.support.argparse_output import without_ansi


pytestmark = [pytest.mark.unit, pytest.mark.error_simulation]


def test_client_shim_forwards_payload_to_broker_socket(tmp_path: Path) -> None:
    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'):
        response = ClientShim(socket_path=socket_path).forward_payload(
            b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
        )

    assert response == b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'


def test_client_shim_injects_profile_into_mcp_tool_requests(tmp_path: Path) -> None:
    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    client_cwd = str(Path.cwd())
    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"list","result":{"tools":[]}}\n') as broker:
        response = ClientShim(
            socket_path=socket_path,
            profile="llm-profile",
            session_id="llm-session-a",
        ).forward_payload(
            b'{"jsonrpc":"2.0","id":"list","method":"tools/list"}\n'
        )

    assert response == b'{"jsonrpc":"2.0","id":"list","result":{"tools":[]}}\n'
    assert json.loads(broker.received.decode("utf-8")) == {
        "jsonrpc": "2.0",
        "id": "list",
        "method": "tools/list",
        "params": {
            "profile": "llm-profile",
            "broker_session_id": "llm-session-a",
            "broker_client_cwd": client_cwd,
        },
    }

    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"call","result":{"content":[]}}\n') as broker:
        ClientShim(
            socket_path=socket_path,
            profile="llm-profile",
            session_id="llm-session-a",
        ).forward_payload(
            b'{"jsonrpc":"2.0","id":"call","method":"tools/call",'
            b'"params":{"name":"broker.search_tools","arguments":{"query":"repo"}}}\n'
        )

    assert json.loads(broker.received.decode("utf-8")) == {
        "jsonrpc": "2.0",
        "id": "call",
        "method": "tools/call",
        "params": {
            "name": "broker.search_tools",
            "arguments": {"query": "repo"},
            "profile": "llm-profile",
            "broker_session_id": "llm-session-a",
            "broker_client_cwd": client_cwd,
        },
    }


def test_client_shim_preserves_existing_broker_client_cwd(tmp_path: Path) -> None:
    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    payload = (
        b'{"jsonrpc":"2.0","id":"call","method":"tools/call",'
        b'"params":{"name":"fake.echo","arguments":{},'
        b'"broker_client_cwd":"/tmp/client-project"}}\n'
    )
    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"call","result":{}}\n') as broker:
        ClientShim(socket_path=socket_path, session_id="session-a").forward_payload(payload)

    assert json.loads(broker.received.decode("utf-8"))["params"]["broker_client_cwd"] == (
        "/tmp/client-project"
    )


def test_client_shim_injects_session_when_profile_is_explicit_or_absent(
    tmp_path: Path,
) -> None:
    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    client_cwd = str(Path.cwd())
    payload = (
        b'{"jsonrpc":"2.0","id":"list","method":"tools/list",'
        b'"params":{"profile":"maintenance"}}\n'
    )
    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"list","result":{}}\n') as broker:
        ClientShim(
            socket_path=socket_path,
            profile="llm-profile",
            session_id="llm-session-b",
        ).forward_payload(payload)

    assert json.loads(broker.received.decode("utf-8")) == {
        "jsonrpc": "2.0",
        "id": "list",
        "method": "tools/list",
        "params": {
            "profile": "maintenance",
            "broker_session_id": "llm-session-b",
            "broker_client_cwd": client_cwd,
        },
    }

    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"call","result":{}}\n') as broker:
        ClientShim(socket_path=socket_path, session_id="llm-session-c").forward_payload(
            b'{"jsonrpc":"2.0","id":"call","method":"tools/call",'
            b'"params":{"name":"fake.echo","arguments":{}}}\n'
        )

    assert json.loads(broker.received.decode("utf-8")) == {
        "jsonrpc": "2.0",
        "id": "call",
        "method": "tools/call",
        "params": {
            "name": "fake.echo",
            "arguments": {},
            "broker_session_id": "llm-session-c",
            "broker_client_cwd": client_cwd,
        },
    }


def test_client_shim_preserves_existing_broker_session_and_omits_absent_profile(
    tmp_path: Path,
) -> None:
    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    payload = (
        b'{"jsonrpc":"2.0","id":"call","method":"tools/call",'
        b'"params":{"name":"fake.echo","arguments":{},"broker_session_id":"existing-session"}}\n'
    )
    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"call","result":{}}\n') as broker:
        ClientShim(socket_path=socket_path, session_id="new-session").forward_payload(payload)

    assert json.loads(broker.received.decode("utf-8")) == {
        "jsonrpc": "2.0",
        "id": "call",
        "method": "tools/call",
        "params": {
            "name": "fake.echo",
            "arguments": {},
            "broker_session_id": "existing-session",
            "broker_client_cwd": str(Path.cwd()),
        },
    }

    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"list","result":{}}\n') as broker:
        ClientShim(socket_path=socket_path, session_id="session-only").forward_payload(
            b'{"jsonrpc":"2.0","id":"list","method":"tools/list"}\n'
        )

    assert json.loads(broker.received.decode("utf-8")) == {
        "jsonrpc": "2.0",
        "id": "list",
        "method": "tools/list",
        "params": {
            "broker_session_id": "session-only",
            "broker_client_cwd": str(Path.cwd()),
        },
    }


def test_client_shim_does_not_inject_profile_into_initialize(tmp_path: Path) -> None:
    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"init","result":{}}\n') as broker:
        ClientShim(socket_path=socket_path, profile="codex").forward_payload(
            b'{"jsonrpc":"2.0","id":"init","method":"initialize"}\n'
        )

    assert broker.received == b'{"jsonrpc":"2.0","id":"init","method":"initialize"}\n'


def test_client_shim_leaves_malformed_payloads_unchanged(
    tmp_path: Path,
) -> None:
    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"bad","result":{}}\n') as broker:
        ClientShim(socket_path=socket_path, profile="codex").forward_payload(b'{"bad-json"\n')

    assert broker.received == b'{"bad-json"\n'

    payload = b'{"jsonrpc":"2.0","id":"bad","method":"tools/call","params":[]}\n'
    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"bad","result":{}}\n') as broker:
        ClientShim(
            socket_path=socket_path,
            profile="llm-profile",
            session_id="llm-session-d",
        ).forward_payload(payload)

    assert broker.received == payload


def test_client_shim_reports_missing_broker_socket(tmp_path: Path) -> None:
    from mcp_broker.client import ClientShim, ClientShimError

    socket_path = tmp_path / "missing.sock"

    with pytest.raises(ClientShimError, match="broker socket unavailable"):
        ClientShim(socket_path=socket_path).forward_payload(b"{}\n")


def test_client_shim_maps_stale_socket_connect_errors(tmp_path: Path) -> None:
    from mcp_broker.client import ClientShim, ClientShimError

    socket_path = _socket_path(tmp_path)
    socket_path.write_text("stale", encoding="utf-8")

    try:
        with pytest.raises(ClientShimError, match="broker socket unavailable"):
            ClientShim(socket_path=socket_path).forward_payload(b"{}\n")
    finally:
        socket_path.unlink(missing_ok=True)


def test_client_shim_run_stdio_writes_broker_response(tmp_path: Path) -> None:
    from io import BytesIO

    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    stdin = BytesIO(b'{"jsonrpc":"2.0","id":"stdio","method":"initialize"}\n')
    stdout = BytesIO()

    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"stdio","result":{}}\n'):
        ClientShim(socket_path=socket_path).run_stdio(stdin, stdout)

    assert stdout.getvalue() == b'{"jsonrpc":"2.0","id":"stdio","result":{}}\n'


def test_client_shim_run_stdio_forwards_notifications_without_stdout_response(
    tmp_path: Path,
) -> None:
    from io import BytesIO

    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    stdin = BytesIO(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    stdout = BytesIO()

    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":null,"result":null}\n') as broker:
        ClientShim(socket_path=socket_path, profile="codex").run_stdio(stdin, stdout)

    assert broker.received == b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
    assert stdout.getvalue() == b""


def test_client_shim_treats_invalid_notification_payload_as_request() -> None:
    from mcp_broker.client import _is_jsonrpc_notification

    assert _is_jsonrpc_notification(b'{"jsonrpc":"2.0","method":') is False
    assert _is_jsonrpc_notification(b"\xff") is False


def test_client_shim_notification_detection_decodes_utf8() -> None:
    from mcp_broker.client import _is_jsonrpc_notification

    class TrackingBytes(bytes):
        def __new__(cls) -> "TrackingBytes":
            return super().__new__(cls, b'{"jsonrpc":"2.0","method":"notifications/initialized"}')

        def __init__(self) -> None:
            self.decode_calls: list[str] = []

        def decode(self, encoding: str = "utf-8", errors: str = "strict") -> str:
            self.decode_calls.append(encoding)
            return super().decode(encoding, errors)

    payload = TrackingBytes()

    assert _is_jsonrpc_notification(payload) is True
    assert payload.decode_calls == ["utf-8"]


def test_client_shim_read_response_uses_fixed_chunks_and_raw_join() -> None:
    from mcp_broker.client import _read_response

    class ChunkedSocket:
        def __init__(self) -> None:
            self.calls: list[int] = []
            self.chunks = [b'{"a":', b"1}\n", b"ignored"]

        def recv(self, size: int) -> bytes:
            self.calls.append(size)
            return self.chunks.pop(0)

    client = ChunkedSocket()

    assert _read_response(client) == b'{"a":1}\n'  # type: ignore[arg-type]
    assert client.calls == [65536, 65536]


def test_client_shim_metadata_output_is_compact_utf8_json() -> None:
    from mcp_broker.client import _inject_broker_metadata

    class TrackingBytes(bytes):
        def __new__(cls) -> "TrackingBytes":
            return super().__new__(cls, b'{"jsonrpc":"2.0","id":"x","method":"tools/list"}')

        def __init__(self) -> None:
            self.decode_calls: list[str] = []

        def decode(self, encoding: str = "utf-8", errors: str = "strict") -> str:
            self.decode_calls.append(encoding)
            return super().decode(encoding, errors)

    payload = TrackingBytes()

    outbound = _inject_broker_metadata(payload, "codex", "session-1")

    assert payload.decode_calls == ["utf-8"]
    assert b" " not in outbound
    assert outbound.endswith(b"\n")
    assert json.loads(outbound.decode("utf-8"))["params"] == {
        "profile": "codex",
        "broker_session_id": "session-1",
        "broker_client_cwd": str(Path.cwd()),
    }


def test_client_shim_metadata_encoder_uses_canonical_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_broker import client

    class EncodedJson(str):
        def __new__(cls) -> "EncodedJson":
            return super().__new__(cls, "{}")

        def __init__(self) -> None:
            self.encode_calls: list[str] = []

        def encode(self, encoding: str = "utf-8", errors: str = "strict") -> bytes:
            self.encode_calls.append(encoding)
            return super().encode(encoding, errors)

    encoded_json = EncodedJson()

    def fake_dumps(*args: object, **kwargs: object) -> EncodedJson:
        assert kwargs == {"separators": (",", ":")}
        return encoded_json

    monkeypatch.setattr(client.json, "dumps", fake_dumps)

    assert (
        client._inject_broker_metadata(
            b'{"jsonrpc":"2.0","id":"x","method":"tools/list"}',
            "codex",
            "session-1",
        )
        == b"{}\n"
    )
    assert encoded_json.encode_calls == ["utf-8"]


def test_client_main_returns_success_for_stdio_round_trip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.client import main

    socket_path = _socket_path(tmp_path)
    stdin = BinaryWrapper(b'{"jsonrpc":"2.0","id":"cli","method":"initialize"}\n')
    stdout = BinaryWrapper()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)

    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"cli","result":{}}\n'):
        result = main(["--socket-path", str(socket_path), "--profile", "llm"])

    assert result == 0
    assert stdout.buffer.getvalue() == b'{"jsonrpc":"2.0","id":"cli","result":{}}\n'


def test_client_main_help_and_required_args(capsys: pytest.CaptureFixture[str]) -> None:
    from mcp_broker.client import main

    with pytest.raises(SystemExit) as help_exit:
        main(["--help"])

    assert help_exit.value.code == 0
    captured = capsys.readouterr()
    assert "Run the mcp-broker stdio client shim" in captured.out.splitlines()
    assert "--socket-path" in without_ansi(captured.out)
    assert "--profile" in without_ansi(captured.out)
    assert "--session-id" in without_ansi(captured.out)

    with pytest.raises(SystemExit) as missing_socket_path:
        main([])

    assert missing_socket_path.value.code == 2


def test_client_main_preserves_profile_and_session_id_in_tool_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.client import main

    socket_path = _socket_path(tmp_path)
    monkeypatch.setattr(
        sys,
        "stdin",
        BinaryWrapper(b'{"jsonrpc":"2.0","id":"list","method":"tools/list"}\n'),
    )
    monkeypatch.setattr(sys, "stdout", BinaryWrapper())

    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"list","result":{"tools":[]}}\n') as broker:
        result = main(
            [
                "--socket-path",
                str(socket_path),
                "--profile",
                "codex",
                "--session-id",
                "session-from-cli",
            ]
        )

    assert result == 0
    assert json.loads(broker.received.decode("utf-8"))["params"] == {
        "profile": "codex",
        "broker_session_id": "session-from-cli",
        "broker_client_cwd": str(Path.cwd()),
    }


def test_client_main_reports_missing_socket(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.client import main

    monkeypatch.setattr(sys, "stdin", BinaryWrapper(b'{"jsonrpc":"2.0","id":"cli"}\n'))
    monkeypatch.setattr(sys, "stdout", BinaryWrapper())

    result = main(["--socket-path", str(tmp_path / "missing.sock")])

    captured = capsys.readouterr()
    assert result == 1
    assert "broker socket unavailable" in captured.err


def test_client_main_expands_environment_in_socket_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_broker.client import main

    home = Path(tempfile.mkdtemp(prefix="mbc-home-", dir="/tmp"))
    socket_path = home / "mcp" / "mcp-broker" / "sockets" / "broker.sock"
    socket_path.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "stdin", BinaryWrapper(b'{"jsonrpc":"2.0","id":"cli"}\n'))
    monkeypatch.setattr(sys, "stdout", BinaryWrapper())

    try:
        with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"cli","result":{"ok":true}}\n'):
            result = main(["--socket-path", "$HOME/mcp/mcp-broker/sockets/broker.sock"])
    finally:
        shutil.rmtree(home, ignore_errors=True)

    assert result == 0


def test_an_unterminated_response_at_close_is_not_a_response(tmp_path: Path) -> None:
    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)

    with FakeBrokerSocket(socket_path, b'{"partial":true}'):
        response = ClientShim(socket_path=socket_path).forward_payload(b"{}\n")

    assert response == b"", "a tail with no newline is not a response"


def test_client_shim_keeps_a_complete_response_before_a_close(tmp_path: Path) -> None:
    """The answer ends at the newline; what follows it before the close is no
    part of it. Handing the tail on would put the next answer on its line."""
    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)

    with FakeBrokerSocket(
        socket_path, b'{"jsonrpc":"2.0","id":"one","result":{}}\n{"tail":true}'
    ):
        response = ClientShim(socket_path=socket_path).forward_payload(b"{}\n")

    assert response == b'{"jsonrpc":"2.0","id":"one","result":{}}\n'


def test_client_shim_run_stdio_writes_no_partial_line_for_a_truncated_answer(
    tmp_path: Path,
) -> None:
    """A truncated answer is never written as the tail the shim held, which
    would put the next answer on its line. The request carries an id, so it
    gets the same -32000 the elicitation path answers when the daemon closes
    mid-answer, as one complete line."""
    from io import BytesIO

    from mcp_broker.client import ClientShim

    socket_path = _socket_path(tmp_path)
    stdin = BytesIO(b'{"jsonrpc":"2.0","id":"stdio","method":"initialize"}\n')
    stdout = BytesIO()

    with FakeBrokerSocket(socket_path, b'{"jsonrpc":"2.0","id":"stdio","result":'):
        ClientShim(socket_path=socket_path).run_stdio(stdin, stdout)

    assert json.loads(stdout.getvalue()) == {"jsonrpc": "2.0", "id": "stdio", "error": {
        "code": -32000, "message": "Broker closed before returning a response"}}
    assert stdout.getvalue().count(b"\n") == 1


class FakeBrokerSocket:
    def __init__(self, socket_path: Path, response: bytes) -> None:
        import socket
        import threading

        self.socket_path = socket_path
        self.response = response
        self.received = b""
        self._socket_module = socket
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve)
        self._thread.daemon = True

    def __enter__(self) -> "FakeBrokerSocket":
        self._thread.start()
        self._ready.wait(timeout=2)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._thread.join(timeout=2)
        self.socket_path.unlink(missing_ok=True)

    def _serve(self) -> None:
        with self._socket_module.socket(
            self._socket_module.AF_UNIX,
            self._socket_module.SOCK_STREAM,
        ) as server:
            server.bind(str(self.socket_path))
            server.listen()
            self._ready.set()
            connection, _ = server.accept()
            with connection:
                self.received = connection.recv(4096)
                connection.sendall(self.response)


def _socket_path(tmp_path: Path) -> Path:
    import os

    return Path("/tmp") / f"mcp-broker-client-unit-{os.getpid()}-{tmp_path.name}.sock"


class BinaryWrapper:
    def __init__(self, data: bytes = b"") -> None:
        self.buffer = BytesIO(data)
